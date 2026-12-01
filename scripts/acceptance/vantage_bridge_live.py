"""G12 Vantage bridge live acceptance — a real backend, a real paired credential.

Vantage is an external app that drives ActionMesh on top of the one trusted path.
Nothing here is mocked: a real uvicorn backend runs ActionMesh; a Vantage-shaped
client holds only a pairing-issued credential and a port, exactly what the product
would hand it. It negotiates the versioned contract, proposes intent, executes the
proposal through the real policy engine, reads the run back, and reads the bridge's
evidence bundle. Along the way it proves the bridge is a *descriptor*, not a bypass:

* the contract negotiates (and reports the registry's real capabilities);
* an external propose → execute runs an allowed LOW-risk action and returns evidence;
* an unsupported contract version is refused with 409;
* a revoked credential is refused;
* a body trying to carry ``grants`` is refused — the bridge adds no authority.

The policy is a policy *file* (``ACTIONMESH_POLICY_FILE``), never a request body; it
allows exactly the one tested action and denies the rest. Broad shell is not enabled.
Everything runs in a temporary profile; the user's data is not touched.
"""

from __future__ import annotations

import json
import os
import socket
import subprocess
import tempfile
import time
import urllib.error
import urllib.request

REPO = os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
PY = os.path.join(REPO, ".venv", "bin", "python")

#: The one action this acceptance is allowed to run. LOW risk so a default (LOW)
#: ceiling suffices; the policy file allows exactly this and nothing else.
ACTION = "device.notify"
#: The permission the action needs, which is what a consent is scoped to.
PERMISSION = "device.notify"
ACTOR = "vantage-live"


def free_port() -> int:
    with socket.socket() as probe:
        probe.bind(("127.0.0.1", 0))
        return int(probe.getsockname()[1])


def call(port: int, method: str, path: str, body: object = None, token: str = "") -> dict:
    data = json.dumps(body).encode() if body is not None else None
    request = urllib.request.Request(f"http://127.0.0.1:{port}{path}", data=data, method=method)
    request.add_header("content-type", "application/json")
    if token:
        request.add_header("authorization", f"Bearer {token}")
    try:
        with urllib.request.urlopen(request, timeout=30) as response:
            payload = response.read() or b"{}"
            parsed = json.loads(payload)
            if isinstance(parsed, dict):
                parsed.setdefault("_status", response.status)
            return parsed
    except urllib.error.HTTPError as exc:
        raw = exc.read().decode(errors="replace")
        try:
            parsed = json.loads(raw)
        except ValueError:
            parsed = {"detail": raw[:300]}
        if isinstance(parsed, dict):
            parsed["_status"] = exc.code
        return parsed


RESULTS: list[tuple[str, bool, str]] = []


def check(name: str, ok: bool, detail: str = "") -> None:
    RESULTS.append((name, ok, detail))
    print(f"{'PASS' if ok else 'FAIL'}  {name}" + (f"  [{detail}]" if detail else ""))


def wait_ready(port: int) -> None:
    for _ in range(200):
        try:
            urllib.request.urlopen(f"http://127.0.0.1:{port}/ready", timeout=2)
            return
        except Exception:
            time.sleep(0.25)
    raise SystemExit("backend never became ready")


def main() -> int:
    work = tempfile.mkdtemp(prefix="am-vantage-")
    data = os.path.join(work, "data")
    os.makedirs(data, exist_ok=True)

    policy_path = os.path.join(work, "policy.json")
    with open(policy_path, "w", encoding="utf-8") as handle:
        # One allowed action; everything else fails closed. No broad shell.
        json.dump(
            {"default_decision": "deny",
             "rules": [{"action": ACTION, "decision": "allow"}]},
            handle,
        )

    port = free_port()
    env = {
        **os.environ,
        # The local laptop agent enrolls ACTIONMESH_DEVICE_ID on startup, which is
        # the device a pairing code is minted for (a code pairs *to* an enrolled
        # laptop; it cannot enroll one that does not exist).
        "ACTIONMESH_AGENT": "1",
        "ACTIONMESH_DEVICE_ID": "vantage-device",
        "ACTIONMESH_DEVICE_NAME": "Vantage live laptop",
        "ACTIONMESH_POLICY_FILE": policy_path,
        "ACTIONMESH_AUDIT_DB": os.path.join(data, "audit.db"),
        "ACTIONMESH_VOICEOS_DB": os.path.join(data, "voiceos.db"),
        "ACTIONMESH_DATABASE_URL": "sqlite:///" + os.path.join(data, "executions.db"),
        # Tests/acceptance hammer their own server, so the per-process limiter is off.
        "ACTIONMESH_RATE_LIMIT": "0",
        "PYTHONPATH": REPO,
    }
    server = subprocess.Popen(
        [PY, "-m", "uvicorn", "actionmesh.api:app", "--host", "127.0.0.1", "--port", str(port)],
        env=env, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, cwd=REPO,
    )
    try:
        wait_ready(port)

        # --- (a) the Vantage client pairs, holding only a code and a token ------
        # A pairing code is minted for an enrolled device id. LOW ceiling is the
        # default and is enough for the LOW-risk action under test.
        code = call(port, "POST", "/pairing/code", {"device_id": "vantage-device"})
        paired = call(port, "POST", "/pair",
                      {"code": code.get("code", ""), "device_id": "vantage-phone",
                       "actor_id": ACTOR})
        token = paired.get("token", "")
        check("the Vantage client pairs and receives a credential", bool(token),
              str(paired.get("_detail", paired.get("detail", "")))[:80])
        if not token:
            raise SystemExit("cannot continue without a credential")

        # --- (a) contract negotiation -----------------------------------------
        contract = call(port, "GET", "/bridge/v1/contract?contract_version=1", token=token)
        check("contract negotiation succeeds for the current version",
              contract.get("_status") == 200 and contract.get("contract_version") == 1,
              f"status={contract.get('_status')} cv={contract.get('contract_version')}")
        advertised = {cap["action"] for cap in contract.get("capabilities", [])}
        check("the descriptor advertises the registry's real capability",
              ACTION in advertised, f"advertised {len(advertised)} actions")

        # --- (b) propose -> execute an allowed LOW-risk action -----------------
        # The client proposes from intent, then runs the *proposal* through the
        # ordinary /execute, exactly as the descriptor says. The credential's actor
        # must itself hold the grant: a credential authorizes nothing on pairing.
        # The grant is the human's act, recorded server-side by the actor's own device.
        consent = call(port, "POST", "/consents",
                       {"scope": PERMISSION, "max_risk": "low"}, token=token)
        check("the client records its own scoped consent (server-side, no body grants)",
              consent.get("_status") == 200, f"status={consent.get('_status')}")

        proposal = call(port, "POST", "/plan",
                        {"intent": "notify laptop: the build is green"}, token=token)
        actions = proposal.get("actions") or []
        check("the client proposes candidate actions from intent", bool(actions),
              f"{len(actions)} action(s)")

        graph = {
            "intent": "external propose then execute",
            "nodes": [
                {"node_id": "a1", "node_type": "action",
                 # ``risk_level`` states this action as LOW. The definition is LOW too,
                 # so ``max(action, definition)`` stays LOW and the default (LOW) ceiling
                 # covers it; a body can never lower below the definition's own risk.
                 "action": {"type": ACTION, "provider": "mock", "risk_level": "low",
                            "parameters": {"device_id": "laptop",
                                           "title": "Build green"}},
                 "depends_on": []},
                {"node_id": "end", "node_type": "end", "depends_on": ["a1"]},
            ],
        }
        run = call(port, "POST", "/execute", {"graph": graph}, token=token)
        check("an external propose -> execute runs the allowed action",
              run.get("state") == "success",
              f"state={run.get('state')} error={str(run.get('error'))[:100]}")
        execution_id = run.get("execution_id", "")

        # The run is read back through the ordinary status route the descriptor names.
        status = call(port, "GET", f"/executions/{execution_id}", token=token)
        check("the client reads its own execution back",
              status.get("_status") == 200 and status.get("state") == "success",
              f"status={status.get('_status')} state={status.get('state')}")

        # --- (d) bridge evidence bundle for a mission --------------------------
        # Mission *creation* is a local-operator act; it is not the bridge's job and
        # the operator creates one here owned by this actor's principal. The bridge
        # then reads its evidence over the paired credential — scoped to the actor.
        mission = call(port, "POST", "/voiceos/missions",
                       {"objective": "watch the demo service", "actor_id": ACTOR,
                        "resources": ["demo.service"],
                        "success_conditions": [{"kind": "process_running",
                                                "resource": "demo.service"}]})
        mission_id = mission.get("mission_id", "")
        check("the operator creates a mission for this actor",
              bool(mission_id), str(mission.get("detail", ""))[:80])
        evidence = call(port, "GET", f"/bridge/v1/missions/{mission_id}/evidence", token=token)
        check("the bridge returns a mission evidence bundle",
              evidence.get("_status") == 200 and evidence.get("mission_id") == mission_id,
              f"status={evidence.get('_status')}")
        verification = evidence.get("verification") or {}
        check("the evidence bundle does not let the executor certify itself",
              verification.get("executor_certifies_itself") is False,
              str(verification)[:80])

        # --- (c) an unsupported contract version is refused --------------------
        bad_version = call(port, "GET", "/bridge/v1/contract?contract_version=999", token=token)
        check("an unsupported contract version is refused with 409",
              bad_version.get("_status") == 409, f"status={bad_version.get('_status')}")

        # --- (e) a body trying to carry grants is refused ---------------------
        smuggled = call(port, "POST", "/execute", {
            "graph": {"nodes": [{"node_id": "end", "node_type": "end"}]},
            "grants": [{"scope": ACTION}],
        }, token=token)
        check("a body trying to carry grants is refused",
              smuggled.get("_status") == 400, f"status={smuggled.get('_status')}")

        # --- (d) a revoked credential is refused ------------------------------
        # Revoking the device invalidates its credentials; the token then cannot
        # reach even the descriptor surface.
        revoked = call(port, "POST", "/devices/vantage-phone/revoke", {})
        check("the device can be revoked", revoked.get("_status") in (200, None),
              f"status={revoked.get('_status')}")
        after = call(port, "GET", "/bridge/v1/contract", token=token)
        check("a revoked credential is refused", after.get("_status") == 401,
              f"status={after.get('_status')}")
    finally:
        server.terminate()
        try:
            server.wait(timeout=10)
        except subprocess.TimeoutExpired:
            server.kill()

    failed = [name for name, ok, _ in RESULTS if not ok]
    print(f"\n{len(RESULTS) - len(failed)}/{len(RESULTS)} checks passed")
    return 1 if failed else 0


if __name__ == "__main__":
    raise SystemExit(main())
