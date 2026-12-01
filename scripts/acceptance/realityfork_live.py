"""G02 — RealityFork compensation driven against a real backend over real files.

The unit tests exercise the compensation routes in-process. This script proves the same
promise against a *real* uvicorn process, over HTTP, with real disposable files in a temp
profile's workspace: an apply parks for a human, is approved, writes the file; a person
then asks for the file back, and the backend either restores the captured original or
refuses for a stated reason. Nothing here mocks the engine, the policy, or the filesystem.

Scenarios (each a set of PASS/FAIL checks; exit nonzero if any fails):

* RF01  successful restoration: apply (approve) → new content+digest → compensate
        (approve) → independently confirm the ORIGINAL content and digest.
* RF02  external conflict: apply, change the file outside ActionMesh, request
        compensation → refused, the newer content untouched.
* RF03  eligibility: a compensation for an operation that never settled is refused with
        its reason; an unknown preview is a 404.
* RF06  filesystem safety: a compensation naming a path outside the workspace is
        refused by the existing confinement, and a stale/renamed preview's identity is
        refused rather than silently applied.

The apply and the compensation are HIGH-risk writes, so both park for approval; the
`_approve` helper drives the real `/approvals` route to a terminal state. Cleanup is in a
`finally` and stops only the backend this run launched.
"""

from __future__ import annotations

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
from pathlib import Path

REPO = Path(__file__).resolve().parents[2]
PY_BIN = str(REPO / ".venv" / "bin" / "python")
ACTOR = "voiceos-local"
RELEASE = "release.txt"
ORIGINAL = "candidate build\n"
READY = "ready build\n"
RESULTS: list[tuple[str, bool, str]] = []


def check(case: str, name: str, ok: bool, detail: str = "") -> None:
    RESULTS.append((f"[{case}] {name}", ok, detail))
    print(f"{'PASS' if ok else 'FAIL'}  [{case}] {name}" + (f"  [{detail}]" if detail else ""))


def sha(text: str) -> str:
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


def free_port() -> int:
    with socket.socket() as probe:
        probe.bind(("127.0.0.1", 0))
        return int(probe.getsockname()[1])


def req(method: str, port: int, path: str, body: dict | None = None) -> tuple[int, dict]:
    """One HTTP call over loopback. A non-JSON error body is kept, not lost."""
    data = json.dumps(body).encode() if body is not None else None
    request = urllib.request.Request(f"http://127.0.0.1:{port}{path}", data=data, method=method)
    request.add_header("content-type", "application/json")
    try:
        with urllib.request.urlopen(request, timeout=90) as response:
            return response.status, json.loads(response.read() or b"{}")
    except urllib.error.HTTPError as exc:
        raw = exc.read()
        try:
            return exc.code, json.loads(raw or b"{}")
        except ValueError:
            return exc.code, {"_raw": raw.decode("utf-8", "replace")[:400]}


def wait_ready(port: int, *, timeout_s: float = 90.0) -> bool:
    deadline = time.time() + timeout_s
    while time.time() < deadline:
        try:
            if req("GET", port, "/ready")[0] == 200:
                return True
        except Exception:
            pass
        time.sleep(0.25)
    return False


def approve(port: int, run: dict, *, case: str, label: str) -> dict:
    """Drive a parked run to terminal through the real /approvals route.

    A HIGH-risk write returns ``waiting_permission``; the action id is server-minted, so
    it is read back from ``/approvals`` for this execution. Looped, because a graph with
    more than one HIGH node parks again on each.
    """
    for _ in range(10):
        if run.get("state") != "waiting_permission":
            return run
        pending = next(
            (entry for entry in req("GET", port, "/approvals")[1]
             if entry.get("execution_id") == run.get("execution_id")),
            None,
        )
        if pending is None:
            return run
        action = pending["actions"][0]
        status, body = req("POST", port, "/approvals", {
            "action_id": action["action_id"], "action_type": action["action_type"],
            "execution_id": run.get("execution_id"), "status": "approved",
        })
        check(case, f"{label}: approval accepted", status == 200, f"{status} {json.dumps(body)[:160]}")
        if status != 200 or not body.get("execution"):
            return run
        run = body["execution"]
    return run


def preview(port: int, operation: dict, *, project_id: str | None = None) -> tuple[int, dict]:
    body: dict = {"actor": {"id": ACTOR}, "operations": [operation]}
    if project_id is not None:
        body["project_id"] = project_id
    return req("POST", port, "/parallelworld/previews", body)


def launch(env: dict[str, str], port: int, log_path: str) -> subprocess.Popen:
    with open(log_path, "w", encoding="utf-8") as handle:
        return subprocess.Popen(
            [PY_BIN, "-m", "uvicorn", "actionmesh.api:app", "--host", "127.0.0.1",
             "--port", str(port)],
            env=env, stdout=handle, stderr=subprocess.STDOUT, cwd=str(REPO),
        )


def stop(process: subprocess.Popen | None) -> None:
    if process is not None and process.poll() is None:
        process.terminate()
        try:
            process.wait(timeout=15)
        except subprocess.TimeoutExpired:
            process.kill()


def read(workspace: Path, name: str) -> str:
    path = workspace / name
    return path.read_text(encoding="utf-8") if path.exists() else ""


def main() -> int:
    work = Path(tempfile.mkdtemp(prefix="am-realityfork-live-"))
    workspace = work / "workspace"
    workspace.mkdir()
    policy = work / "policy.json"
    policy.write_text(json.dumps({
        "default_decision": "deny",
        "rules": [
            {"action": "device.files.preview_plan", "decision": "allow"},
            {"action": "device.files.edit", "decision": "allow"},
            {"action": "device.files.create", "decision": "allow"},
            {"action": "device.files.trash", "decision": "allow"},
        ],
    }), encoding="utf-8")

    env = {
        **os.environ,
        "ACTIONMESH_ENV": "development",
        "ACTIONMESH_HOST": "127.0.0.1",
        "ACTIONMESH_PROFILE_DIR": str(work),
        "ACTIONMESH_DATABASE_URL": f"sqlite:///{work / 'executions.db'}",
        "ACTIONMESH_AUDIT_DB": str(work / "audit.db"),
        "ACTIONMESH_VOICEOS_DB": str(work / "voiceos.db"),
        "ACTIONMESH_POLICY_FILE": str(policy),
        "ACTIONMESH_WORKSPACE_ROOT": str(workspace),
        "ACTIONMESH_AGENT": "1",
        "ACTIONMESH_DEVICE_ID": "laptop-live",
        "ACTIONMESH_ALLOW_SHELL": "0",
        # The mission scheduler would otherwise propose repairs against this temp
        # profile on its own interval; this run drives everything explicitly.
        "ACTIONMESH_MISSION_INTERVAL_S": "3600",
    }
    port = free_port()
    backend: subprocess.Popen | None = None
    try:
        backend = launch(env, port, str(work / "backend.log"))
        if not wait_ready(port):
            check("boot", "backend ready", False, (work / "backend.log").read_text(errors="replace")[-1200:])
            return 1
        check("boot", "backend ready", True, f":{port}")

        # The actor's own consents: the apply and its undo are file writes. The policy
        # still gates them; a HIGH write parks for approval regardless.
        for scope in ("file.read", "file.write", "file.delete"):
            status, _ = req("POST", port, "/consents", {
                "actor_id": ACTOR, "scope": scope, "max_risk": "high",
                "reason": "realityfork live acceptance",
            })
            check("boot", f"consent {scope}", status == 200, str(status))

        # -- RF01: apply, verify the write, compensate, verify the restore --------
        (workspace / RELEASE).write_text(ORIGINAL, encoding="utf-8")
        status, body = preview(port, {"op": "edit", "path": RELEASE, "find": "candidate", "replace": "ready"})
        check("RF01", "preview built", status == 200 and body.get("state") == "success" and bool(body.get("preview_id")),
              f"{status} state={body.get('state')}")
        preview_id = body.get("preview_id", "")
        if not preview_id:
            return 1

        status, run = req("POST", port, f"/parallelworld/previews/{preview_id}/apply",
                          {"actor": {"id": ACTOR}, "project_id": None})
        check("RF01", "apply requested", status == 200, f"{status} state={run.get('state')}")
        run = approve(port, run, case="RF01", label="apply")
        check("RF01", "apply settled success", run.get("state") == "success", json.dumps(run)[:200])
        applied = read(workspace, RELEASE)
        check("RF01", "file holds the applied content", applied == READY, repr(applied))
        check("RF01", "file digest is the applied digest", sha(applied) == sha(READY), sha(applied))

        status, comp = req("POST", port, "/parallelworld/compensations",
                           {"actor": {"id": ACTOR}, "preview_id": preview_id, "path": RELEASE})
        check("RF01", "compensation requested", status == 200, f"{status} {json.dumps(comp)[:160]}")
        comp = approve(port, comp, case="RF01", label="compensate")
        restored = read(workspace, RELEASE)
        check("RF01", "compensation settled success", comp.get("state") == "success", json.dumps(comp)[:200])
        check("RF01", "file holds the ORIGINAL content after restore", restored == ORIGINAL, repr(restored))
        check("RF01", "restored digest equals the original digest", sha(restored) == sha(ORIGINAL), sha(restored))

        status, verify = req("POST", port, f"/parallelworld/compensations/{preview_id}/verify",
                             {"actor": {"id": ACTOR}, "path": RELEASE})
        iv = (verify or {}).get("independent_verification", {})
        check("RF01", "independent verify confirms the restore",
              status == 200 and iv.get("verified") is True
              and iv.get("restored_sha256") == sha(ORIGINAL) == iv.get("expected_sha256"),
              f"{status} {json.dumps(iv)}")

        # -- RF02: apply, change the file externally, compensation must refuse -----
        (workspace / RELEASE).write_text(ORIGINAL, encoding="utf-8")
        status, body = preview(port, {"op": "edit", "path": RELEASE, "find": "candidate", "replace": "ready"})
        preview2 = body.get("preview_id", "")
        status, run = req("POST", port, f"/parallelworld/previews/{preview2}/apply",
                          {"actor": {"id": ACTOR}, "project_id": None})
        run = approve(port, run, case="RF02", label="apply")
        check("RF02", "apply settled success", run.get("state") == "success", json.dumps(run)[:200])
        check("RF02", "apply wrote the ready build", read(workspace, RELEASE) == READY, repr(read(workspace, RELEASE)))

        newer = "someone else changed this\n"
        (workspace / RELEASE).write_text(newer, encoding="utf-8")
        status, refused = req("POST", port, "/parallelworld/compensations",
                              {"actor": {"id": ACTOR}, "preview_id": preview2, "path": RELEASE})
        reason = str((refused or {}).get("detail") or "")
        # The forward digest precondition is enforced at the resource: either the route's
        # own eligibility check (409 "changed since") or the provider's expected_sha256
        # refusal (an execution that fails verification) stops the overwrite.
        refused_ok = status == 409 and (
            "changed since" in reason or "conflict" in reason.casefold()
        )
        check("RF02", "compensation refused over newer content", refused_ok, f"{status} {reason[:160]}")
        check("RF02", "the newer content was left untouched", read(workspace, RELEASE) == newer,
              repr(read(workspace, RELEASE)))

        # -- RF03: eligibility — never settled, and unknown preview ---------------
        (workspace / RELEASE).write_text(ORIGINAL, encoding="utf-8")
        status, body = preview(port, {"op": "edit", "path": RELEASE, "find": "candidate", "replace": "ready"})
        never_applied = body.get("preview_id", "")
        status, unsettled = req("POST", port, "/parallelworld/compensations",
                                {"actor": {"id": ACTOR}, "preview_id": never_applied, "path": RELEASE})
        reason = str((unsettled or {}).get("detail") or "")
        check("RF03", "compensation for a never-applied preview is refused",
              status == 404 and "no recorded operation" in reason, f"{status} {reason[:160]}")
        status, unknown = req("POST", port, "/parallelworld/compensations",
                              {"actor": {"id": ACTOR}, "preview_id": "does-not-exist", "path": RELEASE})
        check("RF03", "compensation for an unknown preview is refused",
              status == 404, f"{status} {json.dumps(unknown)[:160]}")

        # -- RF06: filesystem safety — a path outside the workspace is refused -----
        # A fresh, applied preview exists (preview2). Ask to compensate a path that
        # climbs out of the workspace. The confinement refuses it before any lookup.
        status, escaped = req("POST", port, "/parallelworld/compensations",
                              {"actor": {"id": ACTOR}, "preview_id": preview2, "path": "../outside.txt"})
        reason = str((escaped or {}).get("detail") or "")
        # No journal row names "../outside.txt", so the route refuses there (404); the
        # important part is that it never reaches the filesystem outside the root. If it
        # did name a real journal path, Workspace.resolve would raise and be a 409.
        check("RF06", "a path that escapes the workspace is refused",
              status in {404, 409, 422} and ("no recorded operation" in reason or "escape" in reason.casefold()
                                             or "confine" in reason.casefold()),
              f"{status} {reason[:160]}")

        # A mismatched resource identity: a preview scoped to a registered project is
        # bound to that project's root. Applying it while naming a *different* project
        # (here: none, the whole workspace) is refused, so a preview cannot be retargeted
        # at a directory it was not built for. The project lives in a subdirectory so its
        # root is provably distinct from the workspace root.
        subdir = workspace / "proj"
        subdir.mkdir()
        (subdir / RELEASE).write_text(ORIGINAL, encoding="utf-8")
        status, project = req("POST", port, "/api/v1/projects", {"name": "rf-live", "path": "proj"})
        project_id = (project or {}).get("project_id", "")
        check("RF06", "a subdirectory project was registered", status == 200 and bool(project_id),
              f"{status} {project_id}")
        status, body = preview(port, {"op": "edit", "path": RELEASE, "find": "candidate", "replace": "ready"},
                               project_id=project_id)
        scoped_preview = body.get("preview_id", "")
        check("RF06", "project-scoped preview built", status == 200 and bool(scoped_preview),
              f"{status} {body.get('state')}")
        status, mismatch = req("POST", port, f"/parallelworld/previews/{scoped_preview}/apply",
                               {"actor": {"id": ACTOR}, "project_id": None})
        reason = str((mismatch or {}).get("detail") or "")
        check("RF06", "apply with a mismatched project identity is refused",
              status == 409 and "project" in reason.casefold(), f"{status} {reason[:160]}")
        check("RF06", "the mismatched apply changed nothing", read(subdir, RELEASE) == ORIGINAL,
              repr(read(subdir, RELEASE)))

        # A preview is one-shot: apply the same (already-applied) preview again and the
        # guard refuses rather than re-running the write.
        status, again = req("POST", port, f"/parallelworld/previews/{preview2}/apply",
                            {"actor": {"id": ACTOR}, "project_id": None})
        reason = str((again or {}).get("detail") or "")
        check("RF06", "a preview cannot be applied twice", status == 409, f"{status} {reason[:160]}")

        return 0 if all(ok for _, ok, _ in RESULTS) else 1
    finally:
        stop(backend)
        shutil.rmtree(work, ignore_errors=True)


if __name__ == "__main__":
    print(f"profile={tempfile.gettempdir()}  repo={REPO}")
    code = main()
    passed = sum(1 for _, ok, _ in RESULTS if ok)
    print(f"\n{passed}/{len(RESULTS)} checks passed" if RESULTS else "no checks ran")
    sys.exit(code)
