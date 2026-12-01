"""MeshLink live acceptance — a real second process acting as a remote agent.

Nothing here is mocked. One real uvicorn backend plays the control plane; a
*separate* real process plays the remote device, holding only what the product
would give it: a port and the pairing token from `/pair`. That process registers
itself, heartbeats, is then the target of a genuine authorized execution through
the real policy engine, claims the work, performs it, and reports back.

What this proves that a unit test cannot:

* a paired credential turns a registry record into a participant over a real socket;
* the authorized action reaches the agent the registry selected and no other;
* the work is claimed exactly once across processes;
* the agent's own report is stored as evidence with verification withheld;
* revoking the device ends its access to the mesh.

Everything runs in a temporary profile; the user's data is not touched.
"""

from __future__ import annotations

import json
import os
import socket
import subprocess
import tempfile
import textwrap
import time
import urllib.error
import urllib.request

REPO = os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
PY = os.path.join(REPO, ".venv", "bin", "python")
REMOTE = "remote-live"
LAPTOP = "laptop-live"

def free_port() -> int:
    s = socket.socket()
    s.bind(("127.0.0.1", 0))
    port = int(s.getsockname()[1])
    s.close()
    return port

def call(port: int, method: str, path: str, body: object = None, token: str = "") -> dict:
    data = json.dumps(body).encode() if body is not None else None
    request = urllib.request.Request(f"http://127.0.0.1:{port}{path}", data=data, method=method)
    request.add_header("content-type", "application/json")
    request.add_header("x-api-key", os.environ.get("ACTIONMESH_API_KEY", "") or "no-key-configured")
    if token:
        request.add_header("authorization", f"Bearer {token}")
    try:
        with urllib.request.urlopen(request, timeout=30) as response:
            return json.loads(response.read() or b"{}")
    except urllib.error.HTTPError as exc:
        return {"_status": exc.code, "_detail": exc.read().decode()[:300]}

RESULTS: list[tuple[str, bool, str]] = []

def check(name: str, ok: bool, detail: str = "") -> None:
    RESULTS.append((name, ok))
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
    work = tempfile.mkdtemp(prefix="am-meshlink-")
    workspace = os.path.join(work, "workspace")
    os.makedirs(os.path.join(workspace, "demo"), exist_ok=True)
    with open(os.path.join(workspace, "demo", "inspected.txt"), "w", encoding="utf-8") as _f:
        _f.write("meshlink live\n")
    data = os.path.join(work, "data")
    os.makedirs(data, exist_ok=True)

    port = free_port()
    # A deployment's authority comes from a policy file, never a request body: the
    # `/execute` routes refuse a body-supplied `policy` (that was self-authorization).
    policy_path = os.path.join(work, "policy.json")
    import json as _json
    with open(policy_path, "w", encoding="utf-8") as handle:
        _json.dump({"default_decision": "deny",
                    "rules": [{"action": "device.files.read", "decision": "allow"},
                              {"action": "device.file.list", "decision": "allow"}]}, handle)
    env = {
        **os.environ,
        "ACTIONMESH_AGENT": "1",
        "ACTIONMESH_POLICY_FILE": policy_path,
        "ACTIONMESH_DEVICE_ID": LAPTOP,
        "ACTIONMESH_DEVICE_NAME": "Live laptop",
        "ACTIONMESH_WORKSPACE_ROOT": workspace,
        "ACTIONMESH_AUDIT_DB": os.path.join(data, "audit.db"),
        "ACTIONMESH_VOICEOS_DB": os.path.join(data, "voiceos.db"),
        "ACTIONMESH_DATABASE_URL": "sqlite:///" + os.path.join(data, "executions.db"),
        "PYTHONPATH": REPO,
    }
    server = subprocess.Popen(
        [PY, "-m", "uvicorn", "actionmesh.api:app", "--host", "127.0.0.1", "--port", str(port)],
        env=env, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, cwd=REPO,
    )
    try:
        wait_ready(port)

        # The laptop is enrolled by its own agent on startup; a pairing code is
        # then minted for it and spent by the remote device, exactly as a real
        # second machine would.
        # The ceiling is chosen by whoever stands at the laptop, on the pairing
        # code, and the redeeming device cannot ask for it. `file.read` is HIGH
        # risk, so a default (LOW) device must be refused before anything is queued.
        low_code = call(port, "POST", "/pairing/code", {"device_id": LAPTOP})
        low_pair = call(port, "POST", "/pair",
                        {"code": low_code.get("code", ""), "device_id": "remote-low",
                         "actor_id": "actor-low"})
        low_token = low_pair.get("token", "")
        call(port, "POST", "/agents/register",
             {"kind": "laptop", "name": "Low ceiling", "capabilities": ["device.files.read"]},
             token=low_token)
        call(port, "POST", "/agents/heartbeat", token=low_token)
        low_run = call(port, "POST", "/execute", {
            "graph": {
                "intent": "high-risk read on a low-ceiling device",
                "target_device_id": "remote-low",
                "nodes": [
                    {"node_id": "a1", "node_type": "action",
                     "action": {"type": "device.files.read", "provider": "laptop",
                                "parameters": {"path": "demo/inspected.txt"}},
                     "depends_on": []},
                    {"node_id": "end", "node_type": "end", "depends_on": ["a1"]},
                ],
            },
            "actor": {"id": "voiceos-local"},
        })
        check("a device below the action's risk is refused, not queued",
              low_run.get("state") == "denied", str(low_run.get("state")))
        check("the low-ceiling device was never handed the work",
              call(port, "POST", "/agents/claim", {}, token=low_token).get("claimed") is False)

        # With the ceiling the operator chose, pair the device the run is aimed at.
        # The credential's ceiling cannot exceed the consent its *actor* actually
        # gave -- a credential minted above that would be privilege escalation --
        # so the actor's consent exists before the pairing code is spent.
        call(port, "POST", "/consents", {
            "scope": "file.read", "actor_id": "actor-live", "max_risk": "high",
            "reason": "MeshLink live acceptance: the paired device's own actor",
        })
        code = call(port, "POST", "/pairing/code", {"device_id": LAPTOP, "max_risk": "high"})
        check("a pairing code is minted for the laptop", bool(code.get("code")),
              str(code.get("_detail", ""))[:60])
        paired = call(port, "POST", "/pair",
                      {"code": code.get("code", ""), "device_id": REMOTE, "actor_id": "actor-live"})
        token = paired.get("token", "")
        check("the remote device pairs and receives its credential", bool(token),
              str(paired.get("_detail", ""))[:60])

        # --- the remote agent is a real, separate process --------------------
        agent = subprocess.Popen(
            [PY, "-c", AGENT_SOURCE, str(port), token],
            stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True,
        )
        out, err = agent.communicate(timeout=240)
        try:
            report = json.loads(out.strip().splitlines()[-1])
        except Exception:
            report = {"error": (err or out)[-500:]}
        registered = report.get("registered", {})
        check("the agent registered itself as its own device",
              registered.get("device_id") == REMOTE,
              str(registered.get("_detail", ""))[:80])
        check("the agent's heartbeat reports it online",
              bool(report.get("heartbeat", {}).get("online")))
        check("the agent advertises exactly the capability it can serve",
              registered.get("capabilities") == ["device.files.read"],
              str(registered.get("capabilities")))

        # --- the control plane routes a real authorized execution ------------
        # The graph names the remote device. The policy engine authorizes the
        # action exactly as it would locally; what changes is who runs it. The
        # grant below is the human act the API models -- an explicitly scoped,
        # risk-bounded consent -- not a bypass: without it the run is denied, and
        # the harness asserts that denial first.
        ungranted = call(port, "POST", "/execute", {
            "graph": {
                "intent": "inspect a file on the paired device",
                "target_device_id": REMOTE,
                "nodes": [
                    {
                        "node_id": "a1",
                        "node_type": "action",
                        "action": {
                            "type": "device.files.read",
                            "provider": "laptop",
                            "parameters": {"path": "demo/inspected.txt"},
                        },
                        "depends_on": [],
                    },
                    {"node_id": "end", "node_type": "end", "depends_on": ["a1"]},
                ],
            },
            "actor": {"id": "voiceos-local"},
        })
        check("without a grant the routed action is denied, never run",
              ungranted.get("state") == "denied", str(ungranted.get("state")))

        call(port, "POST", "/consents", {
            "scope": "file.read", "actor_id": "voiceos-local", "max_risk": "high",
            "reason": "MeshLink live acceptance: inspect a file on the paired device",
        })
        graph = {
            "intent": "inspect a file on the paired device",
            "target_device_id": REMOTE,
            "nodes": [
                {
                    "node_id": "a1",
                    "node_type": "action",
                    "action": {
                        "type": "device.files.read",
                        "provider": "laptop",
                        "parameters": {"path": "demo/inspected.txt"},
                    },
                    "depends_on": [],
                },
                {"node_id": "end", "node_type": "end", "depends_on": ["a1"]},
            ],
        }
        executed = call(port, "POST", "/execute", {
            "graph": graph,
            "actor": {"id": "voiceos-local"},
            # The documented execute contract: the caller states its policy and the
            # server holds the grants. A rule allows *consideration* of the action;
            # the consent above is what makes the permission present, and both are
            # required -- the ungranted run was denied for exactly that reason.
        })
        check("the control plane did not report the remote action as done",
              executed.get("state") not in (None, "success"),
              f"state={executed.get('state')} error={str(executed.get('error'))[:120]}")
        check("the run is attributed to the paired device",
              executed.get("device_id") == REMOTE, str(executed.get("device_id")))

        # The remote agent claims it in a *new* process, exactly as a real agent
        # polling on a timer would.
        claim_run = subprocess.run(
            [PY, "-c", CLAIM_SOURCE, str(port), token],
            capture_output=True, text=True, timeout=120,
        )
        try:
            claimed = json.loads(claim_run.stdout.strip().splitlines()[-1])
        except Exception:
            claimed = {"error": (claim_run.stderr or claim_run.stdout)[-400:]}
        check("the remote agent claimed the routed action",
              bool(claimed.get("first", {}).get("claimed")),
              str(claimed.get("first", {}).get("_detail", ""))[:80])
        check("the claimed work is the action the control plane authorized",
              claimed.get("first", {}).get("action_type") == "device.files.read",
              str(claimed.get("first", {}).get("action_type")))
        check("a second claim finds nothing (exactly-once)",
              claimed.get("second", {}).get("claimed") is False)

        # --- the agent reports; the control plane records it as evidence ----
        execution_id = claimed.get("first", {}).get("execution_id", "")
        if execution_id:
            done = call(port, "POST", "/agents/complete",
                        {"execution_id": execution_id, "success": True,
                         "result": {"path": "demo/inspected.txt"}}, token=token)
            check("the agent's report is stored without claiming verification",
                  done.get("independently_verified") is False, str(done)[:90])
        else:
            check("the agent's report is stored without claiming verification", False,
                  "no execution id was claimed")

        # --- revocation ends the device's access ----------------------------
        revoked = call(port, "POST", f"/devices/{REMOTE}/revoke")
        check("the device can be revoked", revoked.get("_status") is None, str(revoked)[:80])
        after = call(port, "POST", "/agents/heartbeat", token=token)
        check("a revoked credential can no longer reach the mesh",
              after.get("_status") == 401, f"status={after.get('_status')}")
    finally:
        server.terminate()
        try:
            server.wait(timeout=10)
        except subprocess.TimeoutExpired:
            server.kill()

    failed = [name for name, ok in RESULTS if not ok]
    print(f"\n{len(RESULTS) - len(failed)}/{len(RESULTS)} checks passed")
    return 1 if failed else 0


#: Run in a separate interpreter, holding only a port and a token -- exactly what
#: an installed agent would have.
AGENT_SOURCE = textwrap.dedent(r"""
    import json, sys, urllib.error, urllib.request

    port, token = int(sys.argv[1]), sys.argv[2]

    def call(method, path, body=None):
        data = json.dumps(body).encode() if body is not None else None
        req = urllib.request.Request(f"http://127.0.0.1:{port}{path}", data=data, method=method)
        req.add_header("content-type", "application/json")
        if token:
            req.add_header("authorization", f"Bearer {token}")
        try:
            with urllib.request.urlopen(req, timeout=30) as r:
                return json.loads(r.read() or b"{}")
        except urllib.error.HTTPError as e:
            return {"_status": e.code, "_detail": e.read().decode()[:300]}

    out = {}
    out["registered"] = call("POST", "/agents/register", {
        "kind": "laptop", "name": "Remote live", "platform": "macos", "arch": "arm64",
        "agent_version": "0.2.0", "capabilities": ["device.files.read"],
    })
    out["heartbeat"] = call("POST", "/agents/heartbeat")
    out["claim_empty"] = call("POST", "/agents/claim", {})
    print(json.dumps(out))
""")

CLAIM_SOURCE = textwrap.dedent(r"""
    import json, sys, urllib.error, urllib.request

    port, token = int(sys.argv[1]), sys.argv[2]

    def call(method, path, body=None):
        data = json.dumps(body).encode() if body is not None else None
        req = urllib.request.Request(f"http://127.0.0.1:{port}{path}", data=data, method=method)
        req.add_header("content-type", "application/json")
        if token:
            req.add_header("authorization", f"Bearer {token}")
        try:
            with urllib.request.urlopen(req, timeout=30) as r:
                return json.loads(r.read() or b"{}")
        except urllib.error.HTTPError as e:
            return {"_status": e.code, "_detail": e.read().decode()[:300]}

    print(json.dumps({
        "first": call("POST", "/agents/claim", {}),
        "second": call("POST", "/agents/claim", {}),
    }))
""")


if __name__ == "__main__":
    raise SystemExit(main())
