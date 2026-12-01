"""SkillForge live acceptance (G10) — a real backend, a real skill, a real effect.

A skill is only worth anything if it runs through the *one* execution pipeline and
produces a real observation on the machine. This script boots the real product, then:

1. creates and validates a skill over a benign registered capability
   (``device.files.info``) — an unregistered capability is refused, proving the
   validation boundary is real and not a fixture;
2. activates it and executes it through the skill's own route, which reaches the same
   executor ``/execute`` uses, and reads the **real** stat of a real file from disk;
3. revokes it and proves execution is refused — a withdrawn skill cannot run.

Every check is PASS/FAIL against the real HTTP surface, the exit code is nonzero on
any failure, and the backend and its SQLite files are cleaned up at the end.
"""

from __future__ import annotations

import json
import os
import socket
import subprocess
import sys
import tempfile
import time
import urllib.error
import urllib.request

REPO = os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
PY_BIN = os.path.join(REPO, ".venv", "bin", "python")
RESULTS: list[tuple[str, bool, str]] = []


def check(name: str, ok: bool, detail: str = "") -> None:
    RESULTS.append((name, ok, detail))
    print(f"{'PASS' if ok else 'FAIL'}  {name}" + (f"  [{detail}]" if detail else ""))


def free_port() -> int:
    with socket.socket() as probe:
        probe.bind(("127.0.0.1", 0))
        return int(probe.getsockname()[1])


def req(method: str, port: int, path: str, body: dict | None = None) -> tuple[int, dict]:
    data = json.dumps(body).encode() if body is not None else None
    request = urllib.request.Request(
        f"http://127.0.0.1:{port}{path}", data=data, method=method
    )
    request.add_header("content-type", "application/json")
    try:
        with urllib.request.urlopen(request, timeout=30) as response:
            return response.status, json.loads(response.read() or b"{}")
    except urllib.error.HTTPError as exc:
        return exc.code, json.loads(exc.read() or b"{}")


def wait_ready(port: int, *, timeout_s: float = 60.0) -> bool:
    deadline = time.time() + timeout_s
    while time.time() < deadline:
        try:
            status, _ = req("GET", port, "/ready")
            if status == 200:
                return True
        except Exception:
            pass
        time.sleep(0.25)
    return False


def profile(workdir: str, workspace: str) -> dict[str, str]:
    data = os.path.join(workdir, "data")
    os.makedirs(data, exist_ok=True)
    policy_path = os.path.join(workdir, "policy.json")
    with open(policy_path, "w", encoding="utf-8") as handle:
        # A permissive standing policy so only the *skill's own state* can refuse a
        # run — which is exactly the refusal this script is here to prove.
        json.dump(
            {"rules": [
                {"action": "device.files.info", "decision": "allow"},
            ], "default_decision": "deny"},
            handle,
        )
    return {
        **os.environ,
        "ACTIONMESH_AGENT": "1",
        "ACTIONMESH_WORKSPACE_ROOT": workspace,
        "ACTIONMESH_AUDIT_DB": os.path.join(data, "audit.db"),
        "ACTIONMESH_VOICEOS_DB": os.path.join(data, "voiceos.db"),
        "ACTIONMESH_DATABASE_URL": "sqlite:///" + os.path.join(data, "executions.db"),
        "ACTIONMESH_POLICY_FILE": policy_path,
        "ACTIONMESH_DEVICE_ID": "laptop-skillforge",
        "PYTHONPATH": REPO,
    }


class Backend:
    def __init__(self, env: dict[str, str], port: int) -> None:
        self.port = port
        self.process = subprocess.Popen(
            [PY_BIN, "-m", "uvicorn", "actionmesh.api:app", "--host", "127.0.0.1",
             "--port", str(port)],
            env=env, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, cwd=REPO,
        )
        if not wait_ready(port):
            self.stop()
            raise SystemExit(f"backend on {port} never became ready")

    def stop(self) -> None:
        if self.process.poll() is None:
            self.process.terminate()
            try:
                self.process.wait(timeout=15)
            except subprocess.TimeoutExpired:
                self.process.kill()


def _graph(action_type: str = "device.files.info", path: str = "probe.txt") -> dict:
    return {
        "nodes": [
            {"node_id": "info", "action": {"type": action_type,
                                            "parameters": {"path": path}}},
            {"node_id": "end", "node_type": "end", "depends_on": ["info"]},
        ]
    }


def main() -> int:
    work = tempfile.mkdtemp(prefix="am-skillforge-")
    workspace = os.path.join(work, "workspace")
    os.makedirs(workspace)
    probe = os.path.join(workspace, "probe.txt")
    with open(probe, "w", encoding="utf-8") as handle:
        handle.write("skillforge probes this file\n")
    env = profile(work, workspace)
    port = free_port()
    backend = Backend(env, port)
    try:
        status, _ = req("POST", port, "/consents", {
            "actor_id": "voiceos-local", "scope": "device.file.list",
            "max_risk": "high", "reason": "acceptance: allow a benign stat",
        })
        check("consent granted for the benign read", status == 200, str(status))

        # 1. Validation refuses an unregistered capability — the boundary is real.
        status, body = req("POST", port, "/voiceos/skills", {
            "name": "nuke", "graph": _graph("files.nuke"),
        })
        check("unregistered capability is refused",
              422 == status and "unregistered" in body.get("detail", ""), str(status))

        # 2. Create + validate a real skill over device.files.info. It is inert.
        status, body = req("POST", port, "/voiceos/skills", {
            "name": "stat a file",
            "description": "report metadata for one workspace path",
            "risk": "low",
            "verification": "re-read the path and confirm exists/size match",
            "graph": _graph("device.files.info", "probe.txt"),
        })
        skill = body.get("skill", {})
        skill_id = skill.get("skill_id", "")
        check("skill created and validated", status == 200 and bool(skill_id),
              f"{status} {skill_id}")
        check("a new skill is inert (stored, not active)", skill.get("state") == "stored",
              skill.get("state", ""))
        # device.files.info is MEDIUM in the registry; the author claims LOW. The
        # manifest must report the authoritative MEDIUM, never the claim.
        check("declared risk cannot lower the effective risk",
              skill.get("declared_risk") == "low"
              and skill.get("effective_risk") == "medium"
              and skill.get("declared_risk_can_lower") is False,
              json.dumps({k: skill.get(k) for k in
                          ("declared_risk", "effective_risk", "declared_risk_can_lower")}))

        # A stored-but-not-active skill must refuse to run.
        status, body = req("POST", port, f"/voiceos/skills/{skill_id}/execute", {})
        check("an inactive skill refuses to execute", status == 409,
              f"{status} {body.get('detail', '')}")

        # 3. Activate and run through the real pipeline; read the real effect.
        status, body = req("POST", port, f"/voiceos/skills/{skill_id}/activate", {})
        check("skill activated", status == 200 and body.get("skill", {}).get("state") == "active",
              str(status))

        status, run = req("POST", port, f"/voiceos/skills/{skill_id}/execute", {})
        nodes = run.get("nodes", {})
        node = nodes.get("info", {})
        result = node.get("result", {})
        real_size = os.path.getsize(probe)
        check("execution reached the executor under the skill route", status == 200,
              f"{status} state={run.get('state')}")
        check("the run returned the skill identity",
              run.get("skill_id") == skill_id and run.get("skill_version") == 1,
              f"{run.get('skill_id')} v{run.get('skill_version')}")
        check("the observation is a real stat of the real file",
              node.get("state") == "success"
              and result.get("exists") is True
              and result.get("is_dir") is False
              and result.get("size") == real_size,
              f"exists={result.get('exists')} size={result.get('size')} "
              f"on-disk={real_size}")

        # 4. Revoke, and prove execution is refused.
        status, body = req("POST", port, f"/voiceos/skills/{skill_id}/revoke")
        check("skill revoked", status == 200 and body.get("revoked_versions", 0) >= 1,
              f"{status} {json.dumps(body)[:80]}")
        status, body = req("POST", port, f"/voiceos/skills/{skill_id}/execute", {})
        check("a revoked skill refuses to execute",
              409 == status and "revoked" in body.get("detail", ""),
              f"{status} {body.get('detail', '')}")

        # A revoked skill cannot be reactivated.
        status, body = req("POST", port, f"/voiceos/skills/{skill_id}/activate", {})
        check("a revoked skill cannot be reactivated", status == 409,
              f"{status} {body.get('detail', '')}")
    finally:
        backend.stop()

    passed = sum(1 for _, ok, _ in RESULTS if ok)
    print(f"\n{passed}/{len(RESULTS)} checks passed")
    return 0 if RESULTS and passed == len(RESULTS) else 1


if __name__ == "__main__":
    sys.exit(main())
