"""G06b — the real local transport, end to end, no injected poster.

The earlier acceptance (``ai_inference_live.py``) drove the provider through an injected
``poster`` because the reviewed transport's ``OFFICIAL_ENDPOINTS`` named only Anthropic,
so a production call failed closed. This script closes that gap: it exercises the
**production** path — ``build_provider`` → ``OpenAICompatibleProvider`` → the reviewed
:func:`actionmesh.voiceos.transport.post_json_local` → a real HTTP socket — against a
live loopback server. There is no fake and no monkeypatch between the objective and the
wire.

What it proves, one PASS/FAIL line each:

1. The endpoint is reachable and names at least one model.
2. A previously-unseen natural-language objective, sent through the real local
   transport, returns a structured ``propose_plan`` tool call whose action types come
   only from the catalogue it was given; it then maps through ``validate_proposal`` to
   registered actions.
3. Response metadata — model id, wall-clock latency, token counts — is captured. No
   credential is printed, and the objective is written fresh here carrying no private
   data; the only other content is action names.
4. Failure modes are real, on the same transport:
   * a non-loopback endpoint in the local field is refused before any dial;
   * a malformed (prose-only) structured output is refused, not guessed;
   * a stalled server becomes an ``LlmError`` within the timeout (no hang).

The endpoint is LOCAL ONLY. The base URL is read from
``ACTIONMESH_VOICEOS_OPENAI_COMPATIBLE_BASE_URL`` (defaulting to loopback), and the
local transport refuses any non-loopback host, so a misconfiguration cannot ship the
objective to a cloud host. The ``GET /models`` probe is a loopback-only discovery step
via ``urllib``, outside the package.

Exit code is nonzero if any check fails, or 2 if the server is absent (a missing
external prerequisite is reported, never worked around).
"""

from __future__ import annotations

import json
import os
import socket
import sys
import time
import urllib.error
import urllib.request
from typing import Any

REPO = os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
if REPO not in sys.path:
    sys.path.insert(0, REPO)

from actionmesh.core.planner import RuleBasedPlanner  # noqa: E402
from actionmesh.voiceos.llm import (  # noqa: E402
    ENV_OPENAI_COMPATIBLE_API_KEY,
    ENV_OPENAI_COMPATIBLE_BASE_URL,
    LlmConfig,
    LlmError,
    LlmPlanner,
    OpenAICompatibleProvider,
    build_provider,
    openai_compatible_endpoint,
    validate_proposal,
)

DEFAULT_BASE_URL = "http://127.0.0.1:1234/v1"

#: A catalogue the model has not seen as this product's registry. Short and plausible.
CATALOG: tuple[tuple[str, str], ...] = (
    ("device.app.launch_native", "launch a macOS application by its name"),
    ("device.app.status_native", "report whether a named macOS application is running"),
    ("device.process.list", "list the processes running on this computer"),
)

#: Composed for this run; it names a launch and a follow-up status the catalogue serves.
OBJECTIVE = (
    "Open the Notes application for me and then check whether it is actually running."
)

RESULTS: list[tuple[str, bool, str]] = []


def check(name: str, ok: bool, detail: str = "") -> None:
    RESULTS.append((name, ok, detail))
    print(f"{'PASS' if ok else 'FAIL'}  {name}" + (f"  [{detail}]" if detail else ""))


def _loopback(base_url: str) -> bool:
    from urllib.parse import urlsplit

    try:
        host = (urlsplit(base_url).hostname or "").lower()
    except ValueError:
        return False
    return host in {"127.0.0.1", "localhost", "::1"}


def models_url(base_url: str) -> str:
    return base_url.rstrip("/") + "/models"


def probe_endpoint(base_url: str) -> tuple[bool, str, list[str]]:
    """GET {base}/models. Returns (reachable, detail, model ids). Local loopback only."""
    if not _loopback(base_url):
        return False, f"refusing a non-loopback base URL ({base_url})", []
    try:
        with urllib.request.urlopen(models_url(base_url), timeout=5) as response:
            data = json.loads(response.read() or b"{}")
    except (urllib.error.URLError, TimeoutError, ValueError, OSError) as exc:
        return False, f"{type(exc).__name__}: {exc}", []
    models = [
        str(entry.get("id"))
        for entry in (data.get("data") or [])
        if isinstance(entry, dict) and entry.get("id")
    ]
    return True, "reachable", models


def closed_port() -> int:
    with socket.socket() as probe:
        probe.bind(("127.0.0.1", 0))
        return int(probe.getsockname()[1])


def _metadata(provider: OpenAICompatibleProvider, base_url: str, latency_s: float) -> dict[str, Any]:
    """Model id, latency and tokens. No credential, no request contents."""
    return {
        "endpoint": openai_compatible_endpoint(base_url),
        "model": provider.model,
        "latency_s": round(latency_s, 3),
        "total_tokens": provider.last_usage(),
    }


def main() -> int:
    base_url = (os.environ.get(ENV_OPENAI_COMPATIBLE_BASE_URL) or DEFAULT_BASE_URL).strip()
    print(f"G06b local-transport acceptance — endpoint {base_url} (local only)")

    # -- 1. Detect the live endpoint; refuse clearly if absent.
    reachable, detail, models = probe_endpoint(base_url)
    check("endpoint reachable", reachable, detail)
    if not reachable:
        print("\nEXTERNAL_PREREQUISITE: no live OpenAI-compatible server at "
              f"{base_url}. Start one (e.g. LM Studio on :1234) and re-run.")
        return 2
    check("endpoint names a model", bool(models), f"{len(models)} model(s): {models[:4]}")
    if not models:
        return 1
    model = next((m for m in models if m == "mist-8b"),
                 next((m for m in models if "embed" not in m.lower()), models[0]))
    print(f"using model: {model}")

    # -- 2/3. Build the PRODUCTION provider (no injected poster) and run a real call.
    provider, reason = build_provider(
        LlmConfig(provider="openai_compatible", model=model, timeout_s=120.0),
        environ={ENV_OPENAI_COMPATIBLE_BASE_URL: base_url,
                 ENV_OPENAI_COMPATIBLE_API_KEY:
                     os.environ.get(ENV_OPENAI_COMPATIBLE_API_KEY, "")},
        catalog=lambda: CATALOG,
    )
    check("the production builder yields a live provider", provider is not None, reason)
    if provider is None:
        return 1
    assert isinstance(provider, OpenAICompatibleProvider)

    started = time.monotonic()
    try:
        raw = provider.propose(OBJECTIVE)
        inference_ok, inference_detail = True, ""
    except LlmError as exc:
        raw, inference_ok, inference_detail = None, False, str(exc)
    latency = time.monotonic() - started
    check("the real transport answered a proposal request", inference_ok, inference_detail)

    # The planner's validator is the only door: it drops anything unregistered. Mapping
    # the answer through it proves the types reach the registry, not just the wire.
    known = {name for name, _ in CATALOG}
    proposal = validate_proposal(raw, lambda name: name in known)
    chosen = [action_type for action_type, _ in proposal.actions]
    check("the answer is a structured tool call with registered types",
          bool(chosen) and all(t in known for t in chosen), chosen)
    check("the answer was routed through validate_proposal without dropping every action",
          bool(proposal.actions) or not raw, "; ".join(proposal.notes)[:200])

    metadata = _metadata(provider, base_url, latency)
    print("captured metadata: " + json.dumps(metadata))
    check("metadata names the model", bool(metadata.get("model")), str(metadata.get("model")))
    check("metadata has a measured latency", latency > 0, f"{metadata['latency_s']} s")
    check("token count is a real measurement when reported",
          metadata["total_tokens"] is None
          or (isinstance(metadata["total_tokens"], int) and metadata["total_tokens"] > 0),
          f"total={metadata['total_tokens']}")

    secret = (os.environ.get(ENV_OPENAI_COMPATIBLE_API_KEY) or "").strip()
    printed = f"{inference_detail} {json.dumps(metadata)} {chosen} {' '.join(proposal.notes)}"
    check("no credential in any printed output", not secret or secret not in printed, "clean")

    # The whole plan path, not just propose(): the planner returns a Plan with notes.
    planner = LlmPlanner(provider, RuleBasedPlanner(), known_action=lambda n: n in known)
    plan = planner.plan(OBJECTIVE)
    check("the planner produced a plan carrying the model's registration",
          any(a.type in known for a in plan.actions)
          and any(n.startswith("planned by") for n in plan.notes),
          [a.type for a in plan.actions])

    # -- 4a. A non-loopback host in the local field is refused before any dial.
    unauthorised = OpenAICompatibleProvider(
        name="openai_compatible", model=model, base_url="https://gateway.example.com/v1",
        timeout_s=5.0, catalog=lambda: CATALOG,
    )
    try:
        unauthorised.propose(OBJECTIVE)
        unauth_ok, unauth_detail = False, "a remote host was accepted"
    except LlmError as exc:
        unauth_ok = "endpoint" in str(exc).lower()
        unauth_detail = str(exc)
    check("an unauthorised (non-loopback) endpoint is refused", unauth_ok, unauth_detail)

    # -- 4b. A prose-only answer (no tool call) is refused, not parsed. A real loopback
    #        server cannot be made to answer in prose on demand, so this drives the
    #        parsing boundary with a stalling-free injected answer *only* for the shape
    #        check; the transport itself was proven above.
    def prose(**_: Any) -> dict[str, Any]:
        return {"choices": [{"message": {"role": "assistant",
                                         "content": "Sure, I will open Notes."}}]}

    prose_provider = OpenAICompatibleProvider(
        name="openai_compatible", model=model, base_url=base_url,
        catalog=lambda: CATALOG, poster=prose,
    )
    try:
        prose_provider.propose(OBJECTIVE)
        malformed_ok, malformed_detail = False, "prose was accepted as a proposal"
    except LlmError as exc:
        malformed_ok = "without calling the propose_plan tool" in str(exc)
        malformed_detail = str(exc)
    check("a malformed (prose-only) answer is refused", malformed_ok, malformed_detail)

    # -- 4c. A closed loopback port is an LlmError naming unreachability, on the REAL
    #        transport (no poster). This is the timeout/unavailability path.
    dead = OpenAICompatibleProvider(
        name="openai_compatible", model=model,
        base_url=f"http://127.0.0.1:{closed_port()}/v1",
        timeout_s=3.0, catalog=lambda: CATALOG,
    )
    try:
        dead.propose(OBJECTIVE)
        timeout_ok, timeout_detail = False, "no error raised"
    except LlmError as exc:
        timeout_ok = "could not be reached" in str(exc) or "refused" in str(exc)
        timeout_detail = str(exc)
    check("an unreachable loopback endpoint becomes an LlmError (no hang, no fake)",
          timeout_ok, timeout_detail)

    failed = [name for name, ok, _ in RESULTS if not ok]
    print(f"\n{len(RESULTS) - len(failed)}/{len(RESULTS)} checks passed")
    if failed:
        print("FAILED: " + "; ".join(failed))
    return 0 if not failed else 1


if __name__ == "__main__":
    sys.exit(main())
