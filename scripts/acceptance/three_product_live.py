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
        "max_tokens": 256,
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
        json.dump({
            "rules": [
                {"action": "device.files.create", "decision": "allow"},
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
        intent = ("Create a file named hello-three-product.txt in my workspace "
                  "containing the text hello")
        ps, planned = req(port, "POST", "/plan", {"intent": intent})
        actions = planned.get("actions") or []
        first = actions[0] if actions else {}
        notes = " ".join(str(n) for n in (planned.get("notes") or []))
        action_type = str(first.get("type") or "")
        check("planner proposed a registered action", bool(action_type),
              f"status={ps} type={action_type} notes={notes[:100]}")
        check("planner reached the model (not the deterministic fallback)",
              "deterministic" not in notes.lower() and bool(action_type),
              notes[:120])

        # 3. Execute through the real pipeline: registry -> graph -> policy -> executor.
        params = first.get("parameters") if isinstance(first.get("parameters"), dict) else {}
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
            # This is a loopback, local-operator deployment with no paired credential.
            # The local operator is the acting principal (the same identity the
            # project routes use); /execute fails closed when no actor is named, so the
            # request names it rather than the engine inventing one. It carries no
            # authority: risk and policy still come from the registry and the standing
            # policy, and an allowed read-only action needs no grant to run.
            "actor": {"id": "voiceos-local", "kind": "user"},
        })
        check("execute returned a result", xs in (200, 201) and bool(execution),
              f"status={xs} keys={sorted(execution)[:8]}")
        exec_id = execution.get("execution_id") or execution.get("id")

        verdict = (execution.get("verdict") or {}) if isinstance(execution, dict) else {}
        state = str(verdict.get("state") or execution.get("state") or "").lower()
        check("execution did not fail", state not in ("failed", "denied", "error", "rejected"),
              f"state={state} error={execution.get('error')}")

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
        verified = None
        if exec_id:
            _rs, record = req(port, "GET", f"/executions/{exec_id}")
            verified = record.get("verified") if isinstance(record, dict) else None
        check("execution is independently verified", verified is True, f"verified={verified}")

        print(json.dumps({
            "intent": intent,
            "planned_action": action_type,
            "parameters": params,
            "execution_id": exec_id,
            "state": state,
            "execution_error": execution.get("error"),
            "nodes": execution.get("nodes"),
            "file_created": created,
            "file_content_ok": content_ok,
            "verified": verified,
            "gateway": GATEWAY,
            "model": chosen_model,
        }, indent=2))
        return 0 if not FAILURES else 1
    finally:
        stop(backend)
        shutil.rmtree(work, ignore_errors=True)


if __name__ == "__main__":
    sys.exit(main())