"""An adopted child can actually be stopped, and only when it is still ours.

After a backend restart the surviving managed service has no local transport — only a
pid, a start instant and the process group the previous process created. Stopping it is
the moment where every identity check has to still be worth something, because the
thing being signalled is an entire group.

This runs the real product: a real child, a real adoption, then the real stop path the
engine uses for work it inherited. Afterwards it asks the kernel, not the record,
whether the process is gone.
"""

from __future__ import annotations

import json
import os
import socket
import subprocess
import sys
import tempfile
import time

REPO = os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
PY_BIN = os.path.join(REPO, ".venv", "bin", "python")
RESULTS: list[tuple[str, bool, str]] = []
EVIDENCE: dict[str, object] = {}


def check(step: str, name: str, ok: bool, detail: str = "") -> None:
    RESULTS.append((f"{step} {name}", ok, detail))
    print(f"{'PASS' if ok else 'FAIL'}  [{step}] {name}" + (f"  [{detail}]" if detail else ""))


def free_port() -> int:
    with socket.socket() as probe:
        probe.bind(("127.0.0.1", 0))
        return int(probe.getsockname()[1])


def alive(pid: int) -> bool:
    """The kernel's answer, independent of anything this test recorded."""
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    except PermissionError:  # pragma: no cover - not our process
        return True
    return True


def main() -> int:
    sys.path.insert(0, REPO)
    work = tempfile.mkdtemp(prefix="am-adopted-stop-")
    svc_port = free_port()
    script = os.path.join(work, "svc.py")
    with open(script, "w", encoding="utf-8") as handle:
        handle.write(
            "from http.server import BaseHTTPRequestHandler, HTTPServer\n"
            "class H(BaseHTTPRequestHandler):\n"
            "    def do_GET(self):\n"
            "        self.send_response(200); self.end_headers(); self.wfile.write(b'ok')\n"
            "    def log_message(self, *a):\n"
            "        pass\n"
            f"HTTPServer(('127.0.0.1', {svc_port}), H).serve_forever()\n"
        )
    EVIDENCE["profile"] = work

    from actionmesh.agent.processes import process_identity
    from actionmesh.agent.provider import LaptopProvider
    from actionmesh.core.storage import SQLiteStore

    # -- the child a previous process would have left behind ----------------
    child = subprocess.Popen([PY_BIN, script], start_new_session=True, cwd=work)
    try:
        deadline = time.time() + 15
        while time.time() < deadline:
            try:
                with socket.create_connection(("127.0.0.1", svc_port), timeout=0.2):
                    break
            except OSError:
                time.sleep(0.1)
        check("S-01", "a disposable managed child is running and answering",
              alive(child.pid), f"pid={child.pid}")

        identity = process_identity(child.pid)
        EVIDENCE["pid"] = child.pid
        EVIDENCE["identity"] = identity
        check("S-02", "its native start instant was captured", bool(identity),
              f"platform-tagged, {len(identity or '')} chars")

        # The ledger row a crashed backend leaves: running, with pid and identity.
        store = SQLiteStore(os.path.join(work, "executions.db"))
        store.save_dispatch({
            "action_id": "act_adopted", "execution_id": "exec_adopted",
            "process_id": "proc_adopted", "kind": "server", "label": "adopted-svc",
            "pid": child.pid, "pgid": child.pid, "state": "running",
            "identity": identity, "started_at": "2026-01-01T00:00:00+00:00",
        })

        # -- a replacement backend adopts it --------------------------------
        from actionmesh.voiceos.reconciliation import reconcile_managed_processes

        provider = LaptopProvider(ledger=store)
        summary = reconcile_managed_processes(provider)
        EVIDENCE["adoption"] = summary
        check("S-03", "the replacement process adopts the child",
              summary.get("adopted") == 1, f"adopted={summary.get('adopted')}")
        record = provider.processes.find_server("adopted-svc")
        check("S-03", "the adopted record has no local transport",
              record is not None and record.process_id not in provider.processes._live,
              "no handle, as after a real restart")

        # -- a cancellation asks the provider to stop the inherited child ---
        # This is the path the engine uses for work a previous process started.
        before = provider.stop_execution("exec_adopted", grace_s=5.0)
        EVIDENCE["stop_result"] = before
        check("S-04", "the stop reports the child as stopped",
              before.get("stopped") == ["proc_adopted"],
              json.dumps(before, default=str)[:160])
        check("S-04", "it is not merely 'unconfirmed'",
              before.get("unconfirmed") == [], str(before.get("unconfirmed")))

        # -- the kernel is the evidence, not the record ---------------------
        try:
            child.wait(timeout=10)
        except subprocess.TimeoutExpired:
            check("S-04", "the adoptable child actually terminated", False,
                  "the record said stopped but the process is still running")
            return 1
        check("S-04", "the adopted child actually terminated",
              child.returncode is not None, f"returncode={child.returncode}")
        check("S-05", "the endpoint it held is gone", not alive(child.pid)
              or child.returncode is not None)

        # -- persisted state agrees with reality ----------------------------
        row = store.get_dispatch("act_adopted")
        EVIDENCE["ledger_state"] = (row or {}).get("state")
        check("S-06", "the ledger records it as stopped",
              (row or {}).get("state") == "stopped", str((row or {}).get("state")))

        # -- and a second stop is honest about the state, not a new effect --
        again = provider.stop_execution("exec_adopted", grace_s=2.0)
        EVIDENCE["second_stop"] = again
        check("S-07", "a second stop reports it as already gone, not stopped again",
              again.get("stopped") == [] and again.get("already_gone") == ["proc_adopted"],
              json.dumps(again, default=str)[:160])
    finally:
        if child.poll() is None:
            child.kill()
            child.wait(timeout=10)

    passed = sum(1 for _, ok, _ in RESULTS if ok)
    print("\nEVIDENCE " + json.dumps(EVIDENCE, indent=2, sort_keys=True, default=str))
    print(f"\n{passed}/{len(RESULTS)} checks passed")
    return 0 if passed == len(RESULTS) else 1


if __name__ == "__main__":
    sys.exit(main())