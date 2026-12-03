"""Vantage's *actual* wire contract, served over ActionMesh's one pipeline.

The G12 ``/bridge/v1`` surface is a **descriptor**: it tells a client which existing
routes to call. But the real Vantage client (``jarvis/interop/actionmesh.py``) speaks a
different, concrete envelope on ``GET /vantage/v1/discover`` and ``POST /vantage/v1/execute``
and will not call our routes. Rather than change the separate Vantage repository, this
module is an ActionMesh-owned **compatibility adapter**: it parses Vantage's envelope,
validates the request, and drives the *existing* registry → policy → approval → executor →
verification → audit path. It is not a second engine; it holds no grants and never lets a
request body name authority.

Wire contract, taken from Vantage's client (not invented):

    request headers:  Accept, Content-Type, ``X-Interop-Contract: 1.0``,
                      optional ``Authorization: Bearer <credential>``
    response body:    ``{"vantage_contract": "1.0", "ok": bool, "service": "actionmesh",
                        "capability": str, "result": {...}, "error": str}``
    discover result:  ``{"version": str, "capabilities": [str, ...]}``
    execute  body:    ``{"action": str, "confirmation_id": str, "params": {...}?}``
    execute  result:  ``{"receipt_id": str, "state": str, "output": {...}}`` or, when a
                      human still has to approve, ``ok:false`` with a correlation id the
                      client can poll and approve out-of-band.
"""

from __future__ import annotations

from typing import Any

#: The Vantage interop contract version this adapter answers. Kept in step with
#: ``jarvis/interop/_base.py``'s ``CONTRACT_VERSION``. Unknown majors are refused.
VANTAGE_CONTRACT_VERSION = "1.0"

#: The service name a Vantage client expects back.
SERVICE_NAME = "actionmesh"

#: The header Vantage sends and checks.
CONTRACT_HEADER = "X-Interop-Contract"


def envelope(*, ok: bool, capability: str, result: dict[str, Any] | None = None,
             error: str = "") -> dict[str, Any]:
    """A response in exactly Vantage's envelope shape, nothing extra."""
    return {
        "vantage_contract": VANTAGE_CONTRACT_VERSION,
        "ok": bool(ok),
        "service": SERVICE_NAME,
        "capability": capability,
        "result": result or {},
        "error": error,
    }


def contract_compatible(version: str) -> bool:
    """Whether a ``X-Interop-Contract`` value shares our major (Vantage's own rule).

    Vantage tolerates minor differences because the envelope is additive; a non-numeric
    or empty version is refused rather than guessed.
    """
    try:
        major = str(version).strip().split(".")[0]
        ours = VANTAGE_CONTRACT_VERSION.split(".")[0]
        return bool(major) and int(major) == int(ours)
    except (TypeError, ValueError):
        return False


def discover_result(capabilities: list[str]) -> dict[str, Any]:
    """The ``result`` body for a discover call: the advertised capabilities."""
    return {"version": VANTAGE_CONTRACT_VERSION, "capabilities": list(capabilities)}


def parse_execute_request(payload: Any) -> tuple[str, str, dict[str, Any]]:
    """Validate a Vantage execute body, returning ``(action, confirmation_id, params)``.

    Raises :class:`ValueError` with a client-safe sentence for anything malformed. A
    consequential execution with no confirmation id is refused — Vantage itself
    requires one, and accepting it here would let a client skip the human step.
    """
    if not isinstance(payload, dict):
        raise ValueError("the execute body must be a JSON object")
    action = payload.get("action")
    if not isinstance(action, str) or not action.strip():
        raise ValueError("an execution needs a non-empty action name")
    confirmation_id = payload.get("confirmation_id")
    if not isinstance(confirmation_id, str) or not confirmation_id.strip():
        raise ValueError("a consequential execution needs a confirmation id")
    params = payload.get("params", {})
    if params is None:
        params = {}
    if not isinstance(params, dict):
        raise ValueError("execution params must be a JSON object")
    return action.strip(), confirmation_id.strip(), params


def graph_for_action(action_type: str, parameters: dict[str, Any]) -> dict[str, Any]:
    """A one-action graph in the shape ``/execute`` already accepts.

    The graph names *only* the action and its parameters. It carries no grants, no
    policy and no risk: risk is read from the registry by the executor, and the
    deployment's standing policy is applied by the route. A Vantage client cannot lower
    or raise the authoritative risk through this, because nothing here is authority.
    """
    return {
        "intent": f"vantage: {action_type}",
        "nodes": [
            {
                "node_id": "action",
                "node_type": "action",
                "action": {
                    "type": action_type,
                    "provider": "laptop",
                    "parameters": dict(parameters),
                },
            },
            {"node_id": "done", "node_type": "end", "depends_on": ["action"]},
        ],
    }
