"""Workstream B — real macOS process identity acceptance, disposable children."""
import os
import subprocess
import sys
import time

sys.path.insert(0, "/Users/abhijeetmiskin/AppData/ActionMesh-fork")
from actionmesh.agent.processes import (
    ProcessObservation,
    ProcessRecord,
    observe_process,
    process_identity,
    stop_group,
)

results = []
def check(name, ok, detail=""):
    results.append((name, ok, detail))
    print(f"{'PASS' if ok else 'FAIL'}  {name}" + (f"  [{detail}]" if detail else ""))

# 1. Start a disposable managed process and observe its identity.
child = subprocess.Popen(["/bin/sh", "-c", "sleep 60"])
time.sleep(0.25)
ident = process_identity(child.pid)
check("start + observe identity", ident is not None and ident.startswith("darwin:"), ident)

# 2. A live, matching identity reads RUNNING.
check("live child reads running",
      observe_process(child.pid, ident) == ProcessObservation.RUNNING)

# 3. Re-establish identity from a *new* interpreter (simulates backend restart):
#    the ledger row holds only pid + identity string.
r = subprocess.run([sys.executable, "-c",
      "import sys; sys.path.insert(0,'/Users/abhijeetmiskin/AppData/ActionMesh-fork');"
      "from actionmesh.agent.processes import process_identity,observe_process;"
      f"print(process_identity({child.pid}));print(observe_process({child.pid}, {ident!r}))"],
      capture_output=True, text=True)
lines = r.stdout.strip().splitlines()
re_read = lines[0] if lines else ""
verdict = lines[1] if len(lines) > 1 else ""
check("identity survives a new process", re_read == ident, re_read)
check("re-observed as running after restart", verdict == "running", verdict)

# 4. A pid that no longer exists reads GONE.
child.terminate()
child.wait()
time.sleep(0.15)
check("dead child reads gone",
      observe_process(child.pid, ident) == ProcessObservation.GONE)

# 5. Stale identity against an unrelated, same-second process -> GONE, never signalled.
old = subprocess.Popen(["/bin/sh", "-c", "sleep 60"])
time.sleep(0.25)
old_ident = process_identity(old.pid)
old.terminate()
old.wait()
stranger = subprocess.Popen(["/bin/sh", "-c", "sleep 60"], start_new_session=True)
time.sleep(0.25)
stale = ProcessRecord(process_id="p", kind="process", label="l", command="sh",
                      pid=stranger.pid, pgid=stranger.pid, identity=old_ident)
check("stale identity vs unrelated pid reads gone",
      observe_process(stranger.pid, old_ident) == ProcessObservation.GONE)
check("unrelated process is NOT signalled",
      stop_group(stale, grace_s=0.2) is False and stranger.poll() is None)

# 6. Stopping the correct managed process works and is confirmed.
correct = ProcessRecord(process_id="q", kind="process", label="m", command="sh",
                        pid=stranger.pid, pgid=stranger.pid,
                        identity=process_identity(stranger.pid))
check("correct managed process stops", stop_group(correct, grace_s=2.0) is True)
if stranger.poll() is None:
    stranger.kill()
    stranger.wait()
check("stopped process reads gone",
      observe_process(stranger.pid, correct.identity) == ProcessObservation.GONE)

# 7. Insufficient evidence is UNKNOWN, never a guess.
check("no identity -> unknown", observe_process(os.getpid(), None) == ProcessObservation.UNKNOWN)
check("no pid -> unknown", observe_process(None, "darwin:501:1.1:2") == ProcessObservation.UNKNOWN)

failed = [n for n, ok, _ in results if not ok]
print(f"\n{len(results)-len(failed)}/{len(results)} checks passed")
sys.exit(1 if failed else 0)
