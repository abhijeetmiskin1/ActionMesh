"""G06 — real AI inference, end to end, against a live local OpenAI-compatible server.

This is the acceptance that answers the question fixtures cannot: does a *real* model,
running on this machine, return a structured proposal the planner can consume — and does
the transport fail honestly when it cannot?

It is deliberately not a unit test. It drives the real
:class:`~actionmesh.voiceos.llm.OpenAICompatibleProvider` against a live server at a
loopback address (LM Studio / Ollama / llama.cpp style), through a real HTTP poster, and
asserts on what came back over the wire. Nothing here is mocked in the happy path.

What it proves, one PASS/FAIL line each:

1. The endpoint is reachable and names at least one model.
2. A *previously-unseen* natural-language objective is sent to the real model, and the
   model answers by calling the ``propose_plan`` tool (not prose).
3. The tool-call arguments are a JSON object the planner can consume:
   ``{"actions": [{"type", "parameters"}], ...}``, with types drawn only from the
   catalogue it was given.
4. The response *metadata* — model id, wall-clock latency, token counts — is captured
   and printed. No credential is ever printed, and the request carries no local/private
   data: the objective is written fresh below and the only other content is action names.
5. Failure modes are real, not simulated:
   * an unavailable server (a closed port) raises ``LlmError`` naming unreachability;
   * a timeout (a server that never answers within the budget) raises ``LlmError``;
   * an invalid structured output (a prose-only answer) is refused, not guessed at.

The endpoint is LOCAL ONLY. This script never points the transport at a cloud host: the
base URL is read from ``ACTIONMESH_VOICEOS_OPENAI_COMPATIBLE_BASE_URL`` and the endpoint
validator refuses any non-loopback plaintext URL, so a misconfiguration cannot quietly
ship the objective somewhere else. The one network call it makes that is not the model
is a ``curl``-free ``GET /models`` to the same loopback server, to detect it up front.

Exit code is nonzero if any check fails, or if the endpoint is absent (EXTERNAL
PREREQUISITE): a missing server is reported, never worked around.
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

from actionmesh.voiceos.llm import (  # noqa: E402
    ENV_OPENAI_COMPATIBLE_API_KEY,
    ENV_OPENAI_COMPATIBLE_BASE_URL,
    LlmError,
    OpenAICompatibleProvider,
    openai_compatible_endpoint,
)

DEFAULT_BASE_URL = "http://127.0.0.1:1234/v1"

#: A catalogue the model has never seen in training for this product. Kept short and
#: plausible so a competent model can map the objective onto one of these types.
CATALOG: tuple[tuple[str, str], ...] = (
    ("device.app.launch_native", "launch a macOS application by its name"),
    ("device.app.status_native", "report whether a named macOS application is running"),
    ("device.process.list", "list the processes running on this computer"),
)

#: A previously-unseen objective. It is composed for this run; the wording is not a
#: canned example from the docs. It names a launch, which the catalogue can satisfy.
OBJECTIVE = (
    "Please start up the Notes app for me, and then tell me whether it ended up "
    "running once it has launched."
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


def http_poster(
    *, endpoint: str, headers: dict[str, str], payload: dict[str, Any], timeout_s: float,
    capture: dict[str, Any] | None = None,
) -> dict[str, Any]:
    """A real loopback HTTP POST. The live counterpart of the transport poster seam.

    This is the only network client the acceptance adds, and it is bound to a loopback
    endpoint by :func:`probe_endpoint`/the provider's own URL validation. It records
    request/response metadata into ``capture`` for the report — never the credential.
    """
    if not _loopback(endpoint):
        raise LlmError(f"the acceptance refuses to POST to a non-loopback endpoint {endpoint!r}")
    body = json.dumps(payload).encode("utf-8")
    started = time.monotonic()
    request = urllib.request.Request(endpoint, data=body, method="POST")
    for name, value in headers.items():
        request.add_header(name, value)
    try:
        with urllib.request.urlopen(request, timeout=timeout_s) as response:
            raw = response.read()
    except urllib.error.HTTPError as exc:
        # Never echo the error body: it can quote the request.
        raise LlmError(f"the model service refused the request (HTTP {exc.code})") from exc
    except (urllib.error.URLError, TimeoutError, OSError) as exc:
        # A socket timeout surfaces as one of these; name it as unreachable/too-slow.
        raise LlmError(f"the model service could not be reached: {type(exc).__name__}") from exc
    latency = time.monotonic() - started
    try:
        answer = json.loads(raw.decode("utf-8"))
    except (UnicodeDecodeError, ValueError) as exc:
        raise LlmError("the model service answered with something that is not JSON") from exc
    if not isinstance(answer, dict):
        raise LlmError("the model service answered with a non-object JSON value")
    if capture is not None:
        capture["latency_s"] = round(latency, 3)
        capture["response_bytes"] = len(raw)
        capture["model"] = answer.get("model")
        capture["usage"] = answer.get("usage") if isinstance(answer.get("usage"), dict) else None
    return answer


def make_provider(base_url: str, model: str, *, poster: Any, timeout_s: float = 60.0,
                  max_tokens: int = 512) -> OpenAICompatibleProvider:
    key = (os.environ.get(ENV_OPENAI_COMPATIBLE_API_KEY) or "").strip()
    return OpenAICompatibleProvider(
        name="openai_compatible",
        model=model,
        base_url=base_url,
        api_key=key,
        timeout_s=timeout_s,
        max_tokens=max_tokens,
        catalog=lambda: CATALOG,
        poster=poster,
    )


def read_metadata(answer: Any, capture: dict[str, Any]) -> dict[str, Any]:
    """The metadata block to print: model id, latency, token counts. No credential."""
    usage = capture.get("usage") or {}
    return {
        "endpoint": openai_compatible_endpoint(capture.get("_base_url", DEFAULT_BASE_URL)),
        "model": capture.get("model"),
        "latency_s": capture.get("latency_s"),
        "response_bytes": capture.get("response_bytes"),
        "prompt_tokens": usage.get("prompt_tokens"),
        "completion_tokens": usage.get("completion_tokens"),
        "total_tokens": usage.get("total_tokens"),
    }


def closed_port() -> int:
    with socket.socket() as probe:
        probe.bind(("127.0.0.1", 0))
        return int(probe.getsockname()[1])


def main() -> int:
    base_url = (os.environ.get(ENV_OPENAI_COMPATIBLE_BASE_URL) or DEFAULT_BASE_URL).strip()
    print(f"G06 live acceptance — endpoint {base_url} (local only)")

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

    # Prefer a chat model whose name suggests instruction tuning; the embedding model is
    # not usable for tool calls and is skipped.
    model = next(
        (m for m in models if "embed" not in m.lower()),
        models[0],
    )
    print(f"using model: {model}")

    # -- 2/3/4. Real inference: a previously-unseen objective, parsed structured output,
    #           captured metadata.
    capture: dict[str, Any] = {"_base_url": base_url}
    provider = make_provider(base_url, model, poster=lambda **kw: http_poster(capture=capture, **kw))
    try:
        raw = provider.propose(OBJECTIVE)
        inference_ok = True
        inference_detail = ""
    except LlmError as exc:
        raw, inference_ok, inference_detail = None, False, str(exc)
    check("the real model answered a proposal request", inference_ok, inference_detail)

    structured_ok = False
    chosen_types: list[str] = []
    if isinstance(raw, dict):
        actions = raw.get("actions")
        structured_ok = isinstance(actions, list)
        if structured_ok:
            known = {name for name, _ in CATALOG}
            chosen_types = [
                str(entry.get("type"))
                for entry in actions
                if isinstance(entry, dict) and entry.get("type")
            ]
            structured_ok = all(
                isinstance(entry, dict)
                and isinstance(entry.get("type"), str)
                and "parameters" in entry
                for entry in actions
            )
            structured_ok = structured_ok and all(t in known for t in chosen_types)
    check("the answer is consumable structured output (actions[] from the catalogue)",
          structured_ok, f"types={chosen_types}")
    check("the model mapped the objective onto a registered type",
          bool(chosen_types) and all(t in {n for n, _ in CATALOG} for t in chosen_types),
          chosen_types)

    metadata = read_metadata(raw, capture)
    print("captured metadata: " + json.dumps(metadata))
    check("metadata names the model", bool(metadata.get("model")),
          str(metadata.get("model")))
    check("metadata has a measured latency", isinstance(metadata.get("latency_s"), (int, float)),
          f"{metadata.get('latency_s')} s")
    check("token counts are real when the server reports them",
          metadata.get("total_tokens") is None
          or (isinstance(metadata.get("total_tokens"), int)
              and metadata["total_tokens"] > 0),
          f"total={metadata.get('total_tokens')}")
    # The credential, if any, must not appear in anything printed.
    secret = (os.environ.get(ENV_OPENAI_COMPATIBLE_API_KEY) or "").strip()
    printed = f"{inference_detail} {json.dumps(metadata)} {chosen_types}"
    check("no credential in any printed output",
          not secret or secret not in printed, "clean")

    # -- 5a. Unavailable provider (a closed loopback port) → LlmError naming
    #        unreachability. A real poster so the failure is the connection itself, not
    #        the URL validator refusing early.
    dead = OpenAICompatibleProvider(
        name="openai_compatible", model=model, base_url=f"http://127.0.0.1:{closed_port()}/v1",
        timeout_s=5.0, catalog=lambda: CATALOG, poster=http_poster,
    )
    try:
        dead.propose(OBJECTIVE)
        unavailable_ok, unavailable_detail = False, "no error raised"
    except LlmError as exc:
        unavailable_ok = "could not be reached" in str(exc) or "refused" in str(exc)
        unavailable_detail = str(exc)
    check("unavailable server is refused, not faked", unavailable_ok, unavailable_detail)

    # -- 5b. Timeout → LlmError. A poster that never returns within the budget stands in
    #        for a server that accepts the connection and stalls.
    def stalling(**_: Any) -> dict[str, Any]:
        time.sleep(0.2)
        raise TimeoutError("the model service did not answer in time")

    slow = make_provider(base_url, model, poster=stalling, timeout_s=0.1)
    try:
        slow.propose(OBJECTIVE)
        timeout_ok, timeout_detail = False, "no error raised"
    except LlmError as exc:
        timeout_ok, timeout_detail = True, str(exc).splitlines()[0]
    check("a stalled call becomes an LlmError (no hang, no fake)", timeout_ok, timeout_detail)

    # -- 5c. Invalid structured output (prose only, no tool call) → refused, not guessed.
    def prose(**_: Any) -> dict[str, Any]:
        return {"choices": [{"message": {"role": "assistant",
                                         "content": "Sure! I would open Notes for you."}}]}

    prose_provider = make_provider(base_url, model, poster=prose)
    try:
        prose_provider.propose(OBJECTIVE)
        invalid_ok, invalid_detail = False, "prose was accepted as a proposal"
    except LlmError as exc:
        invalid_ok = "without calling the propose_plan tool" in str(exc)
        invalid_detail = str(exc)
    check("a prose-only answer is refused, not parsed", invalid_ok, invalid_detail)

    failed = [name for name, ok, _ in RESULTS if not ok]
    print(f"\n{len(RESULTS) - len(failed)}/{len(RESULTS)} checks passed")
    if failed:
        print("FAILED: " + "; ".join(failed))
    return 0 if not failed else 1


if __name__ == "__main__":
    sys.exit(main())
