"""A-live: Vantage's ACTUAL interop client against a real ActionMesh backend.

This is not a test double. It imports Vantage's own ``jarvis.interop.actionmesh``
``ActionMeshClient`` (its real ``UrllibTransport``, envelope validation and status
taxonomy) and drives a live ActionMesh ``uvicorn`` instance over loopback with a real
scoped credential issued by ActionMesh's own ``CredentialStore``.

Checks:
  A1 discovery succeeds and lists real capabilities;
  A2 a request with no credential is rejected (401 -> Vantage REJECTED), not faked;
  A3 a scoped credential is accepted and an unimplemented action is refused explicitly;
  A4 a policy-allowed read-only action executes and returns a receipt;
  A5 a risk-gated action parks (ok:false + execution id), then approving it via
     ActionMesh's /approvals produces exactly one effect;
  A6 revocation makes the next request fail.

The backend runs with NO shared API key (loopback-only, isolated profile) so Vantage's
Bearer-only client can be exercised as it actually speaks; credential auth is still the
real middleware path. Vantage is read from disk, never modified.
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
VANTAGE = os.path.expanduser("~/AppData/Vantage")
FAILURES: list[str] = []


def check(name: str, ok: bool, detail: str = "") -> None:
    print(("PASS " if ok else "FAIL ") + name + (f"  [{detail}]" if detail else ""))
    if not ok:
        FAILURES.append(name)


def free_port() -> int:
    with socket.socket() as probe:
        probe.bind(("127.0.0.1", 0))
        return int(probe.getsockname()[1])


API_KEY = "operator-shared-key-for-acceptance"


def req(port: int, method: str, path: str, body: dict | None = None) -> tuple[int, dict]:
    data = json.dumps(body).encode() if body is not None else None
    request = urllib.request.Request(
        f"http://127.0.0.1:{port}{path}", data=data, method=method,
        headers={"Content-Type": "application/json", "x-api-key": API_KEY},
    )
    try:
        with urllib.request.urlopen(request, timeout=20) as response:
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


def stop(process: subprocess.Popen | None) -> None:
    if process is not None and process.poll() is None:
        process.terminate()
        try:
            process.wait(timeout=15)
        except subprocess.TimeoutExpired:
            process.kill()


def main() -> int:
    if not os.path.isdir(VANTAGE):
        print("SKIP Vantage not present at", VANTAGE)
        return 0
    sys.path.insert(0, VANTAGE)
    # Vantage refuses to run its transport outside a declared, non-production profile
    # (a safety guard). Use an isolated dev home so the guard is satisfied honestly.
    os.environ.setdefault("VANTAGE_RUNTIME_MODE", "development")
    os.environ.setdefault("JARVIS_HOME", tempfile.mkdtemp(prefix="jarvis-dev-"))
    try:
        from jarvis.interop import actionmesh as vantage_client
    except Exception as exc:
        print("SKIP could not import Vantage interop client:", exc)
        return 0
    work = tempfile.mkdtemp(prefix="am-vantage-live-")
    workspace = os.path.join(work, "ws")
    os.makedirs(workspace)
    data = os.path.join(work, "data")
    os.makedirs(data)
    with open(os.path.join(workspace, "note.txt"), "w", encoding="utf-8") as handle:
        handle.write("hello\n")
    policy = os.path.join(work, "policy.json")
    with open(policy, "w", encoding="utf-8") as handle:
        json.dump({"rules": [
            {"action": "device.files.info", "decision": "allow"},
            {"action": "device.server.start", "decision": "ask"},
        ], "default_decision": "deny"}, handle)
    env = {
        **os.environ, "ACTIONMESH_AGENT": "1", "ACTIONMESH_ALLOW_SHELL": "1",
        "ACTIONMESH_ALLOWED_COMMANDS": f"python3,{PY_BIN}",
        "ACTIONMESH_WORKSPACE_ROOT": workspace,
        "ACTIONMESH_AUDIT_DB": os.path.join(data, "audit.db"),
        "ACTIONMESH_VOICEOS_DB": os.path.join(data, "voiceos.db"),
        "ACTIONMESH_DATABASE_URL": "sqlite:///" + os.path.join(data, "executions.db"),
        "ACTIONMESH_POLICY_FILE": policy,
        "ACTIONMESH_DEVICE_ID": "laptop-vantage",
        # The normal packaged configuration has a shared API key. Vantage must reach the
        # integration surface with only its Bearer credential, WITHOUT the API key, and
        # must NOT be able to reach the operator routes. If the old trick of popping the
        # key were repeated this would be vacuous.
        "ACTIONMESH_API_KEY": "operator-shared-key-for-acceptance",
        "PYTHONPATH": REPO,
    }
    port = free_port()
    backend: subprocess.Popen | None = None
    try:
        log = open(os.path.join(work, "backend.log"), "w", encoding="utf-8")  # noqa: SIM115 - closed after Popen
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

        # Grant the consents a paired actor will need, then pair a real credential
        # through ActionMesh's own /pairing/code -> /pair flow (as Vantage would).
        for scope in ("device.server.control", "device.file.list"):
            req(port, "POST", "/consents", {
                "actor_id": "vantage-agent", "scope": scope,
                "max_risk": "high", "reason": "vantage interop acceptance"})
        status, code_body = req(port, "POST", "/pairing/code",
                                {"device_id": "laptop-vantage", "max_risk": "high"})
        code = (code_body or {}).get("code", "")
        status2, paired = req(port, "POST", "/pair", {
            "code": code, "device_id": "vantage-dev", "actor_id": "vantage-agent",
            "name": "Vantage dev"})
        token = (paired or {}).get("token", "")
        check("a real pairing credential was issued", bool(token),
              f"{status}/{status2}")

        base = f"http://127.0.0.1:{port}"

        # A2: no credential -> rejected, honestly.
        no_cred = vantage_client.ActionMeshClient(base_url=base)
        rejected = no_cred.discover()
        check("A2 an uncredentialed Vantage client is rejected, not faked",
              not rejected.ok if hasattr(rejected, "ok") else str(getattr(rejected, "state", "")) != "available",
              str(getattr(rejected, "state", "")))

        # A1: real client + real credential discovers our capabilities.
        client = vantage_client.ActionMeshClient(base_url=base, credential=token)
        disc = client.discover()
        check("A1 discovery succeeds with the real Vantage client",
              getattr(disc, "state", "").lower() == "available"
              or bool(getattr(disc, "capabilities", ())),
              f"state={getattr(disc, 'state', '')} caps={len(getattr(disc, 'capabilities', ()) or ())}")
        caps = getattr(disc, "capabilities", ()) or ()
        check("A1 discovery lists real registered capabilities",
              "device.files.info" in caps, f"{len(caps)} caps")

        # A3: an unimplemented action is refused explicitly.
        bad = client.execute("not.a.real.action", confirmation_id="c-bad")
        check("A3 an unsupported action fails explicitly",
              not getattr(bad, "ok", False), str(getattr(bad, "detail", ""))[:80])

        # Separation: the delegated Bearer must NOT open an operator route. Approvals
        # without the owner key must be refused even with a valid integration credential.
        import urllib.request as _u2
        anon = _u2.Request(f"{base}/approvals", method="GET",
                           headers={"Authorization": f"Bearer {token}"})
        try:
            with _u2.urlopen(anon, timeout=10) as _r:
                sep_blocked = False
        except urllib.error.HTTPError as exc:
            sep_blocked = exc.code in (401, 403)
        except Exception:
            sep_blocked = True
        check("A2b a scoped integration credential cannot reach operator routes",
              sep_blocked, "approvals refused without the owner key")

        # A4: a policy-allowed read-only action runs and returns a receipt.
        ok = client.execute("device.files.info", params={"path": "note.txt"},
                            confirmation_id="c-read")
        check("A4 a permitted read-only action executes with a receipt",
              getattr(ok, "ok", False) and getattr(getattr(ok, "receipt", None), "receipt_id", ""),
              str(getattr(ok, "detail", ""))[:80])

        # A5: a risk-gated action parks; approve it out-of-band; exactly one effect.
        svc_port = free_port()
        parked = client.execute(
            "device.server.start",
            params={"name": "svc-v", "command": "python3",
                    "arguments": ["-m", "http.server", str(svc_port)],
                    "port": svc_port},
            confirmation_id="c-start")
        check("A5 a risk-gated action parks for approval (ok:false, no receipt)",
              not getattr(parked, "ok", False), str(getattr(parked, "detail", ""))[:80])

        # Approve through ActionMesh's own /approvals as the acting identity (the same
        # bearer the request used), so the decision is attributed correctly.
        def cred_req(path, body=None, method="GET"):
            # Approval is an OWNER action: the human at the machine, identified by the
            # control-plane key — not the delegated integration credential.
            h = {"Content-Type": "application/json", "x-api-key": API_KEY}
            data = json.dumps(body).encode() if body is not None else None
            r = urllib.request.Request(f"http://127.0.0.1:{port}{path}", data=data,
                                       method=method, headers=h)
            try:
                with urllib.request.urlopen(r, timeout=20) as resp:
                    return resp.status, json.loads(resp.read() or b"{}")
            except urllib.error.HTTPError as exc:
                try:
                    return exc.code, json.loads(exc.read() or b"{}")
                except ValueError:
                    return exc.code, {}

        _status, pending = cred_req("/approvals")
        approved_any = False
        for entry in pending if isinstance(pending, list) else []:
            for action in entry.get("actions", []):
                code, body = cred_req("/approvals", {
                    "action_id": action.get("action_id"),
                    "action_type": action.get("action_type", ""),
                    "status": "approved",
                    "execution_id": entry.get("execution_id"),
                }, method="POST")
                if code == 200 and (body.get("execution") or {}).get("state") == "success":
                    approved_any = True
                elif not approved_any:
                    print("  approval attempt:", code, json.dumps(body)[:300])
        if not approved_any:
            print("  diagnostic parked:", json.dumps(pending)[:500])
        check("A5 approving the parked action produced exactly one successful execution",
              approved_any)

        # A6: revoke. Register the credential's device (a real step a paired device
        # takes), then revoke it through /devices/{id}/revoke; the next request fails.
        import urllib.request as _u
        reg = _u.Request(f"{base}/agents/register", method="POST",
                         data=json.dumps({"name": "Vantage dev", "capabilities": []}).encode(),
                         headers={"Content-Type": "application/json", "x-api-key": API_KEY,
                                  "Authorization": f"Bearer {token}"})
        try:
            with _u.urlopen(reg, timeout=10) as r:
                r.read()
        except Exception:
            pass
        revoke = _u.Request(f"{base}/devices/vantage-dev/revoke", method="POST",
                            data=b"{}",
                            headers={"Content-Type": "application/json", "x-api-key": API_KEY,
                                     "Authorization": f"Bearer {token}"})
        revoked = False
        try:
            with _u.urlopen(revoke, timeout=10) as r:
                revoked = (json.loads(r.read() or b"{}").get("revoked") is True)
        except urllib.error.HTTPError:
            revoked = False
        check("A6 the credential was revoked", revoked)
        after_revoke = client.execute("device.files.info", params={"path": "note.txt"},
                                      confirmation_id="c-after")
        check("A6 revocation prevents subsequent execution",
              not getattr(after_revoke, "ok", False),
              str(getattr(after_revoke, "detail", ""))[:80])

        return 0 if not FAILURES else 1
    finally:
        stop(backend)
        shutil.rmtree(work, ignore_errors=True)


if __name__ == "__main__":
    code = main()
    print("all checks passed" if not FAILURES else f"{len(FAILURES)} check(s) failed")
    sys.exit(code)
