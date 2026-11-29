"""A ledger written by the previous schema must not become authority it never had.

Schema v5 added the label a surviving child is re-adopted under. A row written before
that has a pid, a start instant and no name — and the dangerous thing would be to *infer*
one, from a matching port or a process's display name, and adopt whatever is there.

This runs the real migration against a real v4-shaped database, then asks the real
reconciliation what it makes of the result. It also covers the opposite risk: a complete
row must still be adopted, so the refusal is not a wedge.

The database here is a disposable copy built by hand. The user's own store is never
touched.
"""

from __future__ import annotations

import contextlib
import json
import os
import socket
import sqlite3
import subprocess
import sys
import tempfile

REPO = os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
PY_BIN = os.path.join(REPO, ".venv", "bin", "python")
RESULTS: list[tuple[str, bool, str]] = []
EVIDENCE: dict[str, object] = {}

#: The agent_dispatch table exactly as schema v4 left it — identity, no label.
V4_SCHEMA = (
    "CREATE TABLE agent_dispatch (action_id TEXT PRIMARY KEY, execution_id TEXT NOT NULL, "
    "process_id TEXT NOT NULL DEFAULT '', kind TEXT NOT NULL DEFAULT '', "
    "pid INTEGER NOT NULL DEFAULT 0, pgid INTEGER NOT NULL DEFAULT 0, "
    "state TEXT NOT NULL DEFAULT 'running', exit_code INTEGER, "
    "observation TEXT NOT NULL DEFAULT '', started_at TEXT NOT NULL DEFAULT '', "
    "ended_at TEXT NOT NULL DEFAULT '', identity TEXT NOT NULL DEFAULT '')"
)


def check(step: str, name: str, ok: bool, detail: str = "") -> None:
    RESULTS.append((f"{step} {name}", ok, detail))
    print(f"{'PASS' if ok else 'FAIL'}  [{step}] {name}" + (f"  [{detail}]" if detail else ""))


def free_port() -> int:
    with socket.socket() as probe:
        probe.bind(("127.0.0.1", 0))
        return int(probe.getsockname()[1])


def write_service(workspace: str, bind_port: int, *, name: str = "svc.py") -> None:
    project = os.path.join(workspace, "proj")
    os.makedirs(project, exist_ok=True)
    with open(os.path.join(project, name), "w", encoding="utf-8") as handle:
        handle.write(
            "from http.server import BaseHTTPRequestHandler, HTTPServer\n"
            "class H(BaseHTTPRequestHandler):\n"
            "    def do_GET(self):\n"
            "        self.send_response(200); self.end_headers(); self.wfile.write(b'ok')\n"
            "    def log_message(self, *a):\n"
            "        pass\n"
            f"HTTPServer(('127.0.0.1', {bind_port}), H).serve_forever()\n"
        )


def build_v4_database(path: str) -> None:
    """A store file as the previous build would have left it."""
    raw = sqlite3.connect(path)
    try:
        raw.execute(
            "CREATE TABLE execution_records (execution_id TEXT PRIMARY KEY, payload TEXT NOT NULL)"
        )
        raw.execute(
            "CREATE TABLE execution_body (execution_id TEXT PRIMARY KEY, body TEXT NOT NULL)"
        )
        raw.execute(V4_SCHEMA)
        raw.execute("PRAGMA user_version=4")
        raw.commit()
    finally:
        raw.close()


def main() -> int:
    work = tempfile.mkdtemp(prefix="am-legacy-")
    workspace = os.path.join(work, "workspace")
    os.makedirs(workspace)
    svc_port = free_port()
    write_service(workspace, svc_port)
    store_path = os.path.join(work, "executions.db")

    # -- the migration itself, on a copy -------------------------------------
    build_v4_database(store_path)
    sys.path.insert(0, REPO)
    from actionmesh.core.storage import SCHEMA_VERSION, SQLiteStore

    store = SQLiteStore(store_path)
    EVIDENCE["schema_version"] = store.schema_version
    check("L-01", "a v4 database is upgraded, not refused",
          store.schema_version == SCHEMA_VERSION, f"v{store.schema_version}")
    columns = {
        str(row[1]) for row in store.connection.execute(
            "PRAGMA table_info(agent_dispatch)").fetchall()
    }
    check("L-01", "the label column now exists", "label" in columns, ",".join(sorted(columns)))

    # A row from before labels, in exactly the shape the old build wrote.
    store.save_dispatch({
        "action_id": "act_legacy_nolabel", "execution_id": "exec_old",
        "process_id": "proc_old", "kind": "server", "pid": 4242, "pgid": 4242,
        "state": "running", "identity": "darwin:0:1.0:2", "started_at": "2026-01-01T00:00:00+00:00",
    })
    legacy = store.get_dispatch("act_legacy_nolabel")
    check("L-02", "the legacy row is preserved", legacy is not None,
          "present" if legacy else "missing")
    check("L-02", "its missing label stays missing rather than being invented",
          legacy is not None and legacy["label"] == "", repr((legacy or {}).get("label")))
    # Writing that same historical row again must not invent a label from anything else.
    store.save_dispatch({**legacy, "state": "running"})
    check("L-02", "rewriting it does not fabricate a name",
          store.get_dispatch("act_legacy_nolabel")["label"] == "")
    store.close()

    # -- what reconciliation does with it ------------------------------------
    from actionmesh.agent.provider import LaptopProvider
    from actionmesh.core.storage import SQLiteStore as Store
    from actionmesh.voiceos.reconciliation import reconcile_managed_processes

    store = Store(store_path)
    provider = LaptopProvider(ledger=store)
    summary = reconcile_managed_processes(provider)
    EVIDENCE["legacy_summary"] = summary
    entry = next((row for row in summary.get("servers") or []
                  if row.get("process_id") == "proc_old"), {})
    check("L-03", "a nameless historical row is examined",
          bool(entry), f"examined={summary.get('examined')}")
    check("L-03", "it is not adopted", summary.get("adopted") == 0,
          f"adopted={summary.get('adopted')} observed={entry.get('observed')}")
    check("L-03", "no registry record was invented for it",
          provider.processes.find_server("") is None and not provider.processes.records(),
          str(len(provider.processes.records())))
    store.close()

    # -- a complete current row is still adopted -----------------------------
    # The other half: the refusal above must be about the missing identity/label, not a
    # general refusal to adopt after a migration.
    survivor = subprocess.Popen([PY_BIN, "-c",
                                 "import time; time.sleep(60)"], start_new_session=True)
    try:
        from actionmesh.agent.processes import process_identity

        identity = process_identity(survivor.pid)
        store = Store(store_path)
        store.save_dispatch({
            "action_id": "act_current_complete", "execution_id": "exec_new",
            "process_id": "proc_new", "kind": "server", "label": "legacy-svc",
            "pid": survivor.pid, "pgid": survivor.pid, "state": "running",
            "identity": identity, "started_at": "2026-01-02T00:00:00+00:00",
        })
        provider = LaptopProvider(ledger=store)
        summary = reconcile_managed_processes(provider)
        EVIDENCE["complete_summary"] = summary
        check("L-04", "a complete current row is adopted",
              summary.get("adopted") == 1, f"adopted={summary.get('adopted')}")
        adopted = provider.processes.find_server("legacy-svc")
        check("L-04", "it is adopted under its recorded name",
              adopted is not None and adopted.process_id == "proc_new",
              str(adopted.process_id if adopted else ""))

        # -- and a stale identity on that row is not ------------------------
        # A second row naming the *same live pid* with a different start instant —
        # exactly what a reused pid looks like. The earlier complete row is still in the
        # ledger and is still legitimately adopted, so this is judged per row, not by the
        # summary count.
        store.save_dispatch({
            "action_id": "act_pid_mismatch", "execution_id": "exec_mismatch",
            "process_id": "proc_mismatch", "kind": "server", "label": "impostor",
            "pid": survivor.pid, "pgid": survivor.pid, "state": "running",
            "identity": (identity or "").rsplit(":", 2)[0] + ":1.000001:1",
            "started_at": "2026-01-03T00:00:00+00:00",
        })
        provider = LaptopProvider(ledger=store)
        summary = reconcile_managed_processes(provider)
        EVIDENCE["mismatch_summary"] = summary
        rows = {row.get("process_id"): row for row in summary.get("servers") or []}
        impostor = rows.get("proc_mismatch", {})
        EVIDENCE["impostor_entry"] = impostor
        check("L-05", "the reused pid is observed gone, not running",
              impostor.get("observed") == "gone",
              f"observed={impostor.get('observed')} pid={impostor.get('pid')}")
        check("L-05", "and it is not adopted",
              impostor.get("adopted") is not True,
              f"adopted={impostor.get('adopted')} label={impostor.get('label')!r}")
        check("L-05", "the row with the real identity is still adopted",
              rows.get("proc_new", {}).get("adopted") is True,
              f"adopted={rows.get('proc_new', {}).get('adopted')}")
        check("L-05", "no record was created for the impostor",
              provider.processes.find_server("impostor") is None)
        # The substitute is untouched, which is the fact that matters.
        self_alive = survivor.poll() is None
        check("L-05", "the unrelated process was never signalled", self_alive,
              f"returncode={survivor.returncode}")
        store.close()
    finally:
        if survivor.poll() is None:
            survivor.kill()
        with contextlib.suppress(subprocess.TimeoutExpired):
            survivor.wait(timeout=10)

    passed = sum(1 for _, ok, _ in RESULTS if ok)
    print("\nEVIDENCE " + json.dumps(EVIDENCE, indent=2, sort_keys=True, default=str))
    print(f"\n{passed}/{len(RESULTS)} checks passed")
    return 0 if passed == len(RESULTS) else 1


if __name__ == "__main__":
    sys.exit(main())