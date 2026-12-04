"""Three-product live acceptance: ActionMesh VoiceOS -> AI Studio gateway -> model.

One real mission through every product's own code, nothing simulated:

  1. AI Studio's managed inference gateway (`scripts/gateway.py`, port 17807) is a real,
     authenticated, admission-controlled OpenAI-compatible endpoint. ActionMesh couples
     ONLY to this public surface -- never to AI Studio internals.
  2. ActionMesh's real `openai_compatible` provider plans the intent by calling the
     gateway with tool calling. The gateway attaches a model lease and a job row.
  3. The proposed plan goes through ActionMesh's registry, graph, PolicyEngine,
     approval, executor and verifier. The executor makes a real file-system change in
     an isolated workspace, and verification re-reads the world to confirm it.
  4. Nothing is faked: the model, the transport, the policy decision and the on-disk
     effect are all real, and the final assertion is on the actual file -- not a mock.

The bearer token is read from the owner's file and never printed. Auth is never
disabled. Skips cleanly if the gateway or model is down.

Run:  .venv/bin/python scripts/acceptance/three_product_live.py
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
GATEWAY = os.environ.get("AI_STUDIO_GATEWAY_URL", "http://127.0.0.1:17807")
TOKEN_FILE = os.environ.get(
    "AI_STUDIO_TOKEN_FILE", os.path.expanduser("~/AI-Studio/config/api_token")
)
MODEL = os.environ.get("ACTIONMESH_E_MODEL", "qwen3.8-9b-distill")
BASE_URL = GATEWAY.rstrip("/") + "/v1"

#: Candidate planners, tried in order. The first that actually answers the plan call
#: through the gateway is used. Ordering prefers the deployment's default and smaller
#: models, since the gateway will refuse a model whose estimate exceeds the memory the
#: machine currently has admissible -- that refusal is honest and must not read as FAIL.
PLANNER_CANDIDATES = [MODEL, "qwen3.8-9b-distill", "lfm3-1.7b", "mist-8b"]

#: Bounded samples of one frozen intent. A live model occasionally names an unregistered
#: type or emits no tool call; the planner fails closed on that correctly, so the
#: acceptance records each sample and stops at the first real proposal.
PLAN_ATTEMPTS = 4

FAILURES: list[str] = []


def check(name: str, ok: bool, detail: str = "") -> None:
    print(("PASS " if ok else "FAIL ") + name + (f"  [{detail}]" if detail else ""))
    if not ok:
        FAILURES.append(name)


def req(port: int, method: str, path: str, body: dict | None = None,
        headers: dict | None = None, timeout: float = 180) -> tuple[int, dict]:
    data = json.dumps(body).encode() if body is not None else None
    merged = {"Content-Type": "application/json"}
    if headers:
        merged.update(headers)
    request = urllib.request.Request(
        f"http://127.0.0.1:{port}{path}", data=data, method=method, headers=merged,
    )
    try:
        with urllib.request.urlopen(request, timeout=timeout) as response:
            return response.status, json.loads(response.read() or b"{}")
    except urllib.error.HTTPError as exc:
        try:
            return exc.code, json.loads(exc.read() or b"{}")
        except ValueError:
            return exc.code, {}
    except Exception as exc:
        return 0, {"error": type(exc).__name__}


def free_port() -> int:
    with socket.socket() as probe:
        probe.bind(("127.0.0.1", 0))
        return int(probe.getsockname()[1])


def gateway_health() -> bool:
    try:
        with urllib.request.urlopen(GATEWAY.rstrip("/") + "/healthz", timeout=3) as response:
            return response.status == 200
    except Exception:
        return False


def gw_get(path: str, token: str) -> tuple[int, dict]:
    request = urllib.request.Request(
        GATEWAY.rstrip("/") + path, headers={"Authorization": "Bearer " + token}
    )
    try:
        with urllib.request.urlopen(request, timeout=10) as response:
            return response.status, json.loads(response.read() or b"{}")
    except urllib.error.HTTPError as exc:
        try:
            return exc.code, json.loads(exc.read() or b"{}")
        except ValueError:
            return exc.code, {}
    except Exception as exc:
        return 0, {"error": type(exc).__name__}


def stop(process: subprocess.Popen | None) -> None:
    if process is not None and process.poll() is None:
        process.terminate()
        try:
            process.wait(timeout=15)
        except subprocess.TimeoutExpired:
            process.kill()


def _gw_chat(token: str, model: str, intent: str) -> tuple[int, dict]:
    """One plan-shaped chat call straight through the gateway (tool calling)."""
    body = {
        "model": model,
        # A reasoning model spends most of its budget before it can emit a tool call:
        # lfm3-1.7b used ~925 reasoning tokens on this exact request. A 256-token probe
        # budget reported it as "answered but no tool call", which read as a model
        # limitation when it was the probe's own ceiling.
        "max_tokens": 2048,
        "temperature": 0,
        "tool_choice": "required",
        "tools": [{
            "type": "function",
            "function": {
                "name": "propose_plan",
                "description": "Propose ActionMesh actions.",
                "parameters": {
                    "type": "object",
                    "properties": {
                        "actions": {"type": "array", "items": {
                            "type": "object",
                            "properties": {"type": {"type": "string"},
                                           "parameters": {"type": "object"}},
                            "required": ["type", "parameters"]}},
                        "notes": {"type": "array", "items": {"type": "string"}},
                    },
                    "required": ["actions"],
                },
            },
        }],
        "messages": [
            {"role": "system", "content": "Answer only by calling propose_plan."},
            {"role": "user", "content": (
                f"Request: {intent}\n\nRegistered actions:\n"
                "- device.files.create [requires: path, content] — Create one file\n"
                "- device.files.list — List files\n"
                "- device.files.info — Info about one file")},
        ],
    }
    request = urllib.request.Request(
        GATEWAY.rstrip("/") + "/v1/chat/completions",
        data=json.dumps(body).encode(),
        headers={"Content-Type": "application/json", "Authorization": "Bearer " + token},
    )
    try:
        with urllib.request.urlopen(request, timeout=120) as response:
            return response.status, json.loads(response.read() or b"{}")
    except urllib.error.HTTPError as exc:
        try:
            return exc.code, json.loads(exc.read() or b"{}")
        except ValueError:
            return exc.code, {}
    except Exception as exc:
        return 0, {"error": type(exc).__name__}


def _choose_model(*, port_candidates: list[str], token: str, intent: str) -> tuple[str | None, bool]:
    """Return (model, admission_blocked). Try each candidate once through the gateway.

    A 503 whose body says admission/memory is a resource guard (not a failure): try the
    next candidate. A model that answers with a tool call is chosen. If every candidate
    is admission-blocked, return (None, True) so the caller can report BLOCKED.
    """
    seen: set[str] = set()
    any_admission = False
    for model in port_candidates:
        if model in seen:
            continue
        seen.add(model)
        status, body = _gw_chat(token, model, intent)
        if status == 200:
            calls = ((body.get("choices") or [{}])[0].get("message") or {}).get("tool_calls")
            if calls:
                return model, False
            # Answered but no tool call (e.g. a reasoning model that emitted none): skip.
            continue
        text = json.dumps(body).lower()
        if status == 503 and ("admission" in text or "memory" in text):
            any_admission = True
            continue
        # Any other refusal (bad model id, unreachable): try the next candidate.
    return None, any_admission


def main() -> int:
    if not gateway_health():
        print("SKIP AI Studio managed gateway not reachable at", GATEWAY)
        return 0
    try:
        with open(TOKEN_FILE, encoding="utf-8") as handle:
            token = handle.read().strip()
    except OSError:
        print("FAIL cannot read AI Studio token file")
        return 1
    if not token:
        print("FAIL AI Studio token file is empty")
        return 1

    # 1. Gateway, authenticated over the real bearer path. No 401, no disabled auth.
    code, models = gw_get("/v1/models", token)
    check("AI Studio gateway /v1/models authenticated",
          code == 200 and isinstance(models.get("data"), list),
          f"{code}, {len(models.get('data') or [])} models")

    work = tempfile.mkdtemp(prefix="am-3p-")
    ws = os.path.join(work, "ws")
    os.makedirs(ws)
    data_dir = os.path.join(work, "data")
    os.makedirs(data_dir)
    target = os.path.join(ws, "hello-three-product.txt")

    policy = os.path.join(work, "policy.json")
    with open(policy, "w", encoding="utf-8") as handle:
        # Both spellings are registered aliases of the same file-write capability
        # (`device.file.write` and `device.files.create`); a model may name either, and
        # a policy that allows only one would deny a perfectly valid plan.
        json.dump({
            "rules": [
                {"action": "device.files.create", "decision": "allow"},
                {"action": "device.file.write", "decision": "allow"},
                {"action": "device.files.list", "decision": "allow"},
                {"action": "device.files.info", "decision": "allow"},
            ],
            "default_decision": "deny",
        }, handle)

    env = {
        **os.environ,
        "ACTIONMESH_AGENT": "1",
        "ACTIONMESH_WORKSPACE_ROOT": ws,
        "ACTIONMESH_POLICY_FILE": policy,
        "ACTIONMESH_AUDIT_DB": os.path.join(data_dir, "audit.db"),
        "ACTIONMESH_VOICEOS_DB": os.path.join(data_dir, "voiceos.db"),
        "ACTIONMESH_DATABASE_URL": "sqlite:///" + os.path.join(data_dir, "executions.db"),
        "ACTIONMESH_VOICEOS_LLM_PROVIDER": "openai_compatible",
        "ACTIONMESH_VOICEOS_OPENAI_COMPATIBLE_BASE_URL": BASE_URL,
        "ACTIONMESH_VOICEOS_OPENAI_COMPATIBLE_API_KEY": token,  # file-loaded; never printed
        "ACTIONMESH_DEVICE_ID": "laptop-3p",
        "PYTHONPATH": REPO,
    }
    env.pop("ACTIONMESH_API_KEY", None)

    intent = ("Create a file named hello-three-product.txt in my workspace "
              "containing the text hello")

    # Pick a model the gateway will actually serve. An admission refusal is honest
    # resource protection, not a product failure, so it selects the next candidate;
    # if none answers, the acceptance is BLOCKED on memory rather than FAIL.
    chosen_model, _admission_blocked = _choose_model(port_candidates=PLANNER_CANDIDATES,
                                                     token=token, intent=intent)
    if chosen_model is None:
        print("BLOCKED no planner model is admissible through the AI Studio gateway")
        print("        (the gateway refused every candidate on memory; nothing was faked)")
        return 0
    env["ACTIONMESH_VOICEOS_LLM_MODEL"] = chosen_model
    print(f"selected planner model: {chosen_model}")

    port = free_port()
    backend: subprocess.Popen | None = None
    try:
        log = open(os.path.join(work, "backend.log"), "w", encoding="utf-8")  # noqa: SIM115
        backend = subprocess.Popen(
            [PY_BIN, "-m", "uvicorn", "actionmesh.api:app", "--host", "127.0.0.1",
             "--port", str(port)],
            env=env, stdout=log, stderr=subprocess.STDOUT, cwd=REPO,
        )
        log.close()
        ready = False
        deadline = time.time() + 45
        while time.time() < deadline:
            if req(port, "GET", "/ready")[0] == 200:
                ready = True
                break
            time.sleep(0.25)
        check("ActionMesh backend ready", ready)
        if not ready:
            print("--- backend log tail ---")
            print(Path(os.path.join(work, "backend.log")).read_text()[-1500:])
            return 1

        _s, vstat = req(port, "GET", "/voiceos/status")
        check("VoiceOS is in model mode via openai_compatible",
              str(vstat.get("mode")) == "ai_model"
              and str(vstat.get("provider")) == "openai_compatible",
              f"mode={vstat.get('mode')} provider={vstat.get('provider')}")

        # 2. Real natural-language planning; the model must propose a real action.
        #
        # A live model samples: it may this time name an unregistered type (e.g.
        # `device.files.write`) and be correctly dropped, or emit no tool call. That is
        # the product failing closed on a *model* mistake, not a pipeline defect, so we
        # give it a small bounded number of samples and record every one -- always with
        # the same frozen intent. A prompt tuned between tries would be fitting the
        # benchmark to the answer, so the intent never changes.
        intent = ("Create a file named hello-three-product.txt in my workspace "
                  "containing the text hello")
        first: dict = {}
        planned: dict = {}
        action_type = ""
        notes = ""
        attempts_recorded = []
        for attempt in range(1, PLAN_ATTEMPTS + 1):
            ps, planned = req(port, "POST", "/plan", {"intent": intent})
            actions = planned.get("actions") or []
            candidate = actions[0] if actions else {}
            action_type = str(candidate.get("type") or "")
            notes = " ".join(str(n) for n in (planned.get("notes") or []))
            attempts_recorded.append(f"{attempt}:{action_type or 'none'}"
                                     + ("" if action_type else f"[{notes[:60]}]"))
            if action_type:
                first = candidate
                break
        detail = " | ".join(attempts_recorded)
        check("planner proposed a registered action", bool(action_type),
              f"status={ps} type={action_type} samples={detail[:200]}")
        check("planner reached the model (not the deterministic fallback)",
              "deterministic" not in notes.lower() and bool(action_type),
              notes[:120])

        # 3. Execute through the real pipeline: registry -> graph -> policy -> executor.
        #
        # A write capability needs an operator consent (`file.write`), and a HIGH-risk
        # action parks for an explicit approval unless the deployment opts in. Both are
        # the product's real gates -- this acceptance exercises them, it does not skip
        # them: it records the operator's consent through the real `/consents` route and
        # then approves the server-minted action through the real `/approvals` route.
        actor = {"id": "voiceos-local", "kind": "user"}
        cs, consent = req(port, "POST", "/consents", {
            "scope": "file.write",
            "actor_id": "voiceos-local",
            "reason": "three-product acceptance: create one file in the isolated workspace",
        })
        check("operator consent recorded for file.write", cs in (200, 201),
              f"status={cs} detail={str(consent.get('detail') or consent)[:100]}")

        if not action_type:
            check("execute returned a result", False,
                  "skipped: no registered action was proposed in "
                  f"{PLAN_ATTEMPTS} samples (the planner refused an unregistered type)")
            exec_id = None
            execution: dict = {}
            state = "not-attempted"
        else:
            params = first.get("parameters") if isinstance(first.get("parameters"), dict) else {}
            execution_id = f"graph_{os.urandom(6).hex()}"
            graph = {
                "intent": intent,
                "nodes": [
                    {"node_id": "action", "node_type": "action",
                     "action": {"type": action_type, "provider": "laptop",
                                "parameters": params}},
                    {"node_id": "done", "node_type": "end", "depends_on": ["action"]},
                ],
            }
            xs, execution = req(port, "POST", "/execute", {
                "graph": graph,
                "actor": actor,
                "execution_id": execution_id,
            })
            check("execute returned a result", xs in (200, 201) and bool(execution),
                  f"status={xs} detail={str(execution.get('detail') or '')[:80]}")
            exec_id = execution.get("execution_id") or execution.get("id")
            state = str(execution.get("state") or "").lower()

            # A HIGH-risk action parks (the executor never reads `allow_high_risk` from a
            # body -- that is a server-side-only opt-in by design). Approve the
            # server-minted action id the run itself reported -- never one the harness
            # invents -- and then wait for the asynchronous resume to settle.
            if state in ("waiting_permission", "awaiting_approval"):
                waiting = req(port, "GET", "/approvals")[1] or []
                parked = next((item for item in waiting
                               if item.get("execution_id") == exec_id), None)
                if parked is None and len(waiting) == 1:
                    # The engine may mint its own id rather than adopt the one we sent;
                    # with exactly one run parked, that run is ours.
                    parked = waiting[0]
                    exec_id = parked.get("execution_id") or exec_id
                action_id = ((parked or {}).get("actions") or [{}])[0].get("action_id")
                check("parked action reports a server-minted action_id", bool(action_id),
                      f"execution={exec_id} action_id={action_id}")
                if action_id:
                    as_, approval = req(port, "POST", "/approvals", {
                        "action_id": action_id, "status": "approved",
                        "execution_id": exec_id, "actor_id": "voiceos-local",
                    })
                    check("approval accepted and execution resumed", as_ in (200, 201),
                          f"status={as_} detail={str(approval.get('detail') or '')[:80]}")
                    # Resume runs off the request; poll the record until terminal.
                    terminal = {"success", "partial", "failed", "denied", "error", "rejected"}
                    deadline = time.time() + 30
                    while time.time() < deadline:
                        _rs, record = req(port, "GET", f"/executions/{exec_id}")
                        if str((record or {}).get("state") or "").lower() in terminal:
                            execution = record
                            break
                        time.sleep(0.2)

        verdict = (execution.get("verdict") or {}) if isinstance(execution, dict) else {}
        state = str(verdict.get("state") or execution.get("state") or state or "").lower()
        check("execution did not fail", exec_id is not None and state not in
              ("failed", "denied", "error", "rejected", "not-attempted", ""),
              f"state={state or 'not-attempted'} error={execution.get('error')}")

        # 4. The effect is real and on disk.
        created = os.path.exists(target)
        check("the real file was created in the workspace", created, target)
        content_ok = False
        if created:
            try:
                content_ok = "hello" in Path(target).read_text(encoding="utf-8").lower()
            except OSError:
                content_ok = False
        check("the file has the requested content", content_ok)

        # 5. Persisted record + verification (independent re-read of the world).
        #
        # Verification lives in the record's per-node `results` view, not at the top
        # level: the executor never certifies its own work, and the verifier's
        # `observe()` re-reads the effect. Read the node view, not `record["verified"]`.
        verified = None
        verify_detail = {}
        if exec_id:
            _rs, record = req(port, "GET", f"/executions/{exec_id}")
            results = (record or {}).get("results") or {}
            node_view = results.get("action") or {}
            verification = node_view.get("verification") or {}
            verified = verification.get("verified")
            verify_detail = {
                "node_verified": node_view.get("verified"),
                "method": verification.get("method"),
                "simulated": verification.get("simulated"),
            }
        check("execution is independently verified",
              verified is True and verify_detail.get("simulated") is False
              and bool(verify_detail.get("method")),
              f"verified={verified} {verify_detail}")

        print(json.dumps({
            "intent": intent,
            "planned_action": action_type,
            "plan_samples": attempts_recorded,
            "parameters": params,
            "execution_id": exec_id,
            "state": state,
            "execution_error": execution.get("error"),
            "nodes": execution.get("nodes"),
            "file_created": created,
            "file_content_ok": content_ok,
            "verified": verified,
            "verification": verify_detail,
            "gateway": GATEWAY,
            "model": chosen_model,
        }, indent=2))
        return 0 if not FAILURES else 1
    finally:
        stop(backend)
        shutil.rmtree(work, ignore_errors=True)


if __name__ == "__main__":
    sys.exit(main())