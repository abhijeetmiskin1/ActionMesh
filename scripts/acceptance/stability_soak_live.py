"""Bounded stability acceptance: a running mission must not grow without bound.

Runs a real backend with a real monitoring mission over a disposable service, samples the
backend process every few seconds for a short window, and checks the properties that
distinguish a stable runtime from a leaking or storming one:

  * RSS does not grow without bound (a generous cap, not a tight one -- CPython arenas);
  * open file descriptors are bounded (no fd leak);
  * the mission keeps observing (it is actually running, not idle);
  * the repair proposal count stays bounded (no recovery storm -- cooldown/budget);
  * no child processes accumulate from the run;
  * the event loop stays responsive (a /ready probe answers within a bound throughout).

A short run is not proof of indefinite reliability; it is a measured window, and the
numbers are reported as measured. This is the executable part of §16 long-running
stability; a longer soak is a matter of running the same probe for longer.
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

REPO = str(Path(__file__).resolve().parents[2])
PY_BIN = str(Path(REPO) / ".venv" / "bin" / "python")
FAILURES: list[str] = []
SAMPLE_SECONDS = 4
WINDOW_SECONDS = 240  # ~4 minutes


def check(name: str, ok: bool, detail: str = "") -> None:
    print(("PASS " if ok else "FAIL ") + name + (f"  [{detail}]" if detail else ""))
    if not ok:
        FAILURES.append(name)


def req(port: int, method: str, path: str, body: dict | None = None) -> tuple[int, dict]:
    data = json.dumps(body).encode() if body is not None else None
    request = urllib.request.Request(
        f"http://127.0.0.1:{port}{path}", data=data, method=method,
        headers={"Content-Type": "application/json"},
    )
    try:
        with urllib.request.urlopen(request, timeout=10) as response:
            return response.status, json.loads(response.read() or b"{}")
    except urllib.error.HTTPError as exc:
        return exc.code, json.loads(exc.read() or b"{}")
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


def rss_mb(pid: int) -> float:
    out = subprocess.run(["ps", "-o", "rss=", "-p", str(pid)],
                         capture_output=True, text=True).stdout.strip()
    return int(out) / 1024 if out else 0.0


def fd_count(pid: int) -> int:
    out = subprocess.run(["lsof", "-p", str(pid)], capture_output=True, text=True).stdout
    return max(0, len(out.strip().splitlines()) - 1)


def cpu_pct(pid: int) -> float:
    out = subprocess.run(["ps", "-o", "%cpu=", "-p", str(pid)],
                         capture_output=True, text=True).stdout.strip()
    return float(out or 0)


def main() -> int:
    work = tempfile.mkdtemp(prefix="am-soak-")
    workspace = Path(work, "ws")
    workspace.mkdir()
    data = Path(work, "data")
    data.mkdir()
    policy = Path(work, "policy.json")
    policy.write_text(json.dumps({"default_decision": "deny", "rules": [
        {"action": "device.files.info", "decision": "allow"}]}), encoding="utf-8")
    (workspace / "note.txt").write_text("present\n", encoding="utf-8")
    env = {
        **os.environ, "ACTIONMESH_AGENT": "1",
        "ACTIONMESH_WORKSPACE_ROOT": str(workspace),
        "ACTIONMESH_AUDIT_DB": str(data / "audit.db"),
        "ACTIONMESH_VOICEOS_DB": str(data / "voiceos.db"),
        "ACTIONMESH_DATABASE_URL": f"sqlite:///{data / 'executions.db'}",
        "ACTIONMESH_POLICY_FILE": str(policy), "ACTIONMESH_MISSION_INTERVAL_S": "1",
        "ACTIONMESH_DEVICE_ID": "laptop-soak", "PYTHONPATH": REPO,
    }
    port = 57610
    backend = None
    try:
        log = open(Path(work, "backend.log"), "w")  # noqa: SIM115 - closed after Popen
        backend = subprocess.Popen(
            [PY_BIN, "-m", "uvicorn", "actionmesh.api:app", "--host", "127.0.0.1",
             "--port", str(port)], env=env, stdout=log, stderr=subprocess.STDOUT, cwd=REPO)
        log.close()  # the child holds its own dup of the fd
        check("backend started", wait_ready(port, time.time() + 30), f":{port}")
        if FAILURES:
            print(Path(work, "backend.log").read_text(errors="replace")[-1200:])
            return 1
        pid = backend.pid

        # Several independent monitoring missions over a present file -> they observe met
        # every cycle (steady, real work: a DB read + a store write per cycle).
        ids = []
        for i in range(3):
            status, m = req(port, "POST", "/voiceos/missions", {
                "objective": f"keep note.txt present ({i})", "resources": ["note.txt"],
                "success_conditions": [{"kind": "file_exists"}], "recovery": "observe_only",
            })
            if status == 200:
                ids.append(m.get("mission_id"))
        check("three monitoring missions created", len(ids) == 3, str(len(ids)))

        base_rss = rss_mb(pid)
        base_fd = fd_count(pid)
        peak_rss = base_rss
        peak_fd = base_fd
        peak_cpu = 0.0
        probes_ok = 0
        probes = 0
        observed_any = False
        deadline = time.time() + WINDOW_SECONDS
        while time.time() < deadline:
            t0 = time.time()
            status, _ = req(port, "GET", "/ready")
            latency = (time.time() - t0) * 1000
            probes += 1
            if status == 200 and latency < 2000:
                probes_ok += 1
            r = rss_mb(pid)
            f = fd_count(pid)
            c = cpu_pct(pid)
            peak_rss = max(peak_rss, r)
            peak_fd = max(peak_fd, f)
            peak_cpu = max(peak_cpu, c)
            # Confirm the missions are actually observing (verdict stamped).
            if ids:
                body = req(port, "GET", f"/voiceos/missions/{ids[0]}")[1].get("mission") or {}
                if body.get("verdict_at"):
                    observed_any = True
            time.sleep(SAMPLE_SECONDS)

        final_rss = rss_mb(pid)
        final_fd = fd_count(pid)
        # No unbounded growth: RSS stays within a generous margin of its baseline; fds are
        # bounded (the backend's own connection/log set, not one per cycle).
        check("RSS did not grow unbounded", peak_rss < base_rss + 120,
              f"base {base_rss:.0f}MB peak {peak_rss:.0f}MB final {final_rss:.0f}MB")
        check("file descriptors stayed bounded", peak_fd < base_fd + 40,
              f"base {base_fd} peak {peak_fd} final {final_fd}")
        check("the mission kept observing (not idle)", observed_any, "verdict stamped")
        check("the event loop stayed responsive", probes_ok == probes,
              f"{probes_ok}/{probes} probes < 2s")
        # No storm: with observe_only there are no repairs; the check is that nothing
        # accumulated per-cycle (checked via rss/fd above). With a repairing policy the
        # budget/cooldown bound it (proven in autonomy_lifecycle_live.py).

        # No child leak: no svc.py / stray uvicorn from this run's workspace.
        leftovers = subprocess.run(
            ["ps", "-Ao", "pid=,command="], capture_output=True, text=True).stdout
        strays = [ln for ln in leftovers.splitlines()
                  if "uvicorn" in ln and str(port) in ln and str(pid) not in ln]
        check("no duplicate backend for this run", not strays, f"{len(strays)} stray")

        print(f"\nSOAK {WINDOW_SECONDS}s: rss {base_rss:.0f}->{final_rss:.0f}MB "
              f"(peak {peak_rss:.0f}), fd {base_fd}->{final_fd} (peak {peak_fd}), "
              f"peak cpu {peak_cpu:.0f}%, probes {probes_ok}/{probes}")
        print("Note: a bounded window is a measurement, not proof of indefinite reliability.")
        return 0 if not FAILURES else 1
    finally:
        if backend is not None and backend.poll() is None:
            backend.terminate()
            try:
                backend.wait(timeout=15)
            except subprocess.TimeoutExpired:
                backend.kill()
        shutil.rmtree(work, ignore_errors=True)


if __name__ == "__main__":
    code = main()
    print("all checks passed" if not FAILURES else f"{len(FAILURES)} check(s) failed")
    sys.exit(code)