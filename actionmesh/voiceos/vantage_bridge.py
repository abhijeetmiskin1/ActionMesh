"""G12 Vantage interoperability: a versioned, authenticated *descriptor* surface.

Vantage is an external intelligence app. It may drive ActionMesh, but only on top
of the one trusted execution path — it does not merge into the product and it never
reaches an internal database directly. This module is the read-only half of that
bridge: pure functions that turn the *existing* application state into two things a
client needs to negotiate with the pipeline:

* a **contract descriptor** — the protocol/contract versions in force, the action
  capabilities the registry actually implements, and the *existing* routes a client
  calls to propose, execute, approve, poll and cancel; and
* an **evidence bundle** — a thin, allowlisted projection over the incident and
  recovery-receipt records VoiceOS already keeps.

It is deliberately not a second engine, a second approval system, or a second
authorization surface. It reads the same ``engine.registry``, the same
``mission_store`` and the same ``_API_CONTRACT`` the rest of the app does, and it
carries no grants: authorization stays with the policy engine, and a bridge request
body may never name ``grants`` or ``policy`` (``api._context`` refuses those).

The contract version is the one thing this module owns. A client names the version it
was built against; an unknown one is refused (409) rather than served a shape it may
misread. Bump :data:`BRIDGE_CONTRACT_VERSION` only when the descriptor's *shape*
changes.
"""

from __future__ import annotations

import contextlib
from typing import Any

from actionmesh import PROTOCOL_VERSION, __version__

#: The bridge contract's own version. Independent of ``PROTOCOL_VERSION`` (the wire
#: protocol, ``AMP/1.0``) and of ``_API_CONTRACT`` (the REST surface's int). A client
#: sends the value it was built against; a mismatch is refused with 409.
BRIDGE_CONTRACT_VERSION = 1

#: The REST surface contract this build speaks, mirrored from ``api._API_CONTRACT``
#: by :func:`contract_descriptor` so the descriptor and the routes cannot disagree.
API_CONTRACT = 1

#: The operations a Vantage client drives, each naming the *existing* route that
#: implements it. There is no bridge-specific execution route: a Vantage client
#: proposes, executes, approves and cancels exactly as any other client does, so a
#: second engine cannot grow here.
OPERATIONS: tuple[dict[str, str], ...] = (
    {"operation": "propose", "method": "POST", "path": "/plan",
     "purpose": "turn natural-language intent into candidate actions (authorizes nothing)"},
    {"operation": "execute", "method": "POST", "path": "/execute",
     "purpose": "run a graph through the policy engine; CRITICAL still needs approval"},
    {"operation": "approve", "method": "POST", "path": "/approvals",
     "purpose": "record a per-action approval for a parked CRITICAL action"},
    {"operation": "pending_approvals", "method": "GET", "path": "/approvals",
     "purpose": "list executions stopped for a human, scoped to the caller"},
    {"operation": "status", "method": "GET", "path": "/executions/{execution_id}",
     "purpose": "read one execution record the caller is allowed to see"},
    {"operation": "list", "method": "GET", "path": "/executions",
     "purpose": "list the caller's recent execution records"},
    {"operation": "cancel", "method": "POST", "path": "/executions/{execution_id}/cancel",
     "purpose": "request cancellation of a run the caller owns"},
)

#: The subset of an incident a client may read. An incident's hypotheses can carry
#: observation *detail*, which for a failing service may quote its output, so only
#: the structured fields are projected — never a raw observation body.
_INCIDENT_FIELDS = (
    "incident_id", "resource", "symptom", "conclusion", "state", "at",
)
_HYPOTHESIS_FIELDS = (
    "hypothesis_id", "fault", "resource", "description", "confidence", "status",
    "diagnostic", "missing", "repair_target",
)


class UnsupportedContractVersion(ValueError):
    """Raised when a client asks for a bridge contract version this build cannot serve.

    A distinct type so the route maps it to 409 (negotiation failed) rather than the
    400 a malformed request earns.
    """


def check_contract_version(requested: object) -> int:
    """Return ``BRIDGE_CONTRACT_VERSION`` if ``requested`` matches it, else raise.

    ``None`` means the client did not negotiate and accepts the current shape. Any
    other value must equal the version exactly: a client built against v2 must not be
    quietly served a v1 descriptor as if the shapes were interchangeable.
    """
    if requested is None:
        return BRIDGE_CONTRACT_VERSION
    # A query parameter arrives as text; accept "1" and 1 alike, refuse anything that
    # is not a clean integer, and never accept a bool (``True`` is not version 1).
    if isinstance(requested, bool):
        raise UnsupportedContractVersion(
            f"contract_version {requested!r} is not an integer"
        )
    try:
        version = int(str(requested).strip())
    except (TypeError, ValueError) as exc:
        raise UnsupportedContractVersion(
            f"contract_version {requested!r} is not an integer"
        ) from exc
    if version != BRIDGE_CONTRACT_VERSION:
        raise UnsupportedContractVersion(
            f"this build speaks bridge contract_version {BRIDGE_CONTRACT_VERSION}, "
            f"not {version}"
        )
    return version


def _capabilities(registry: Any) -> list[dict[str, Any]]:
    """The registry's latest capability per action, in a client-safe shape.

    Read from ``engine.registry`` — the same source ``/capabilities`` serves — so the
    descriptor can never advertise an action the executor would not resolve.
    """
    if registry is None:
        return []
    out: list[dict[str, Any]] = []
    for cap in registry.discover():
        out.append({
            "action": cap.action,
            "version": cap.version,
            "provider": cap.provider,
            "permissions": list(cap.permissions),
            "risk_level": cap.risk_level.value,
        })
    return out


def contract_descriptor(
    registry: Any, *, api_contract: int = API_CONTRACT
) -> dict[str, Any]:
    """The versioned contract a Vantage client reads to negotiate, ready to serialize.

    Names what this build speaks (versions), what it can do (capabilities), and where
    to call to do it (operations). It grants nothing. ``api_contract`` is passed by
    the route from ``api._API_CONTRACT`` so this descriptor and the REST surface can
    never disagree about the contract number.
    """
    return {
        "bridge": "vantage",
        "contract_version": BRIDGE_CONTRACT_VERSION,
        "protocol_version": PROTOCOL_VERSION,
        "api_contract": int(api_contract),
        "backend_version": __version__,
        "capabilities": _capabilities(registry),
        "operations": [dict(op) for op in OPERATIONS],
        # Stated explicitly because it is the invariant a client most needs to know:
        # the bridge never carries authority, and a body may not name it.
        "authority": {
            "grants_in_request_body": False,
            "policy_in_request_body": False,
            "authorization": "policy engine + the actor's consents; approvals are per-action",
        },
    }


def _project(record: dict[str, Any], fields: tuple[str, ...]) -> dict[str, Any]:
    return {name: record[name] for name in fields if name in record}


def incident_view(incident: dict[str, Any]) -> dict[str, Any]:
    """A thin projection of one stored incident, with hypotheses but no raw evidence.

    Reuses the incident records VoiceOS already writes (:mod:`actionmesh.voiceos.incidents`);
    it does not query the incident table directly. Each hypothesis keeps its
    structured fields; the free-text observation detail that can quote a service's
    output stays out.
    """
    view = _project(incident, _INCIDENT_FIELDS)
    view["hypotheses"] = [
        _project(item, _HYPOTHESIS_FIELDS)
        for item in (incident.get("hypotheses") or [])
        if isinstance(item, dict)
    ]
    return view


def find_incident(store: Any, incident_id: str) -> tuple[str, dict[str, Any]] | None:
    """Locate one incident by id across the missions the store holds.

    The mission store indexes incidents by ``mission_id``, not id, so this scans the
    same ``list_missions`` the missions routes use and returns ``(mission_id, record)``
    for the first match — or ``None``. It reads through the store's own accessors.
    """
    if store is None or not incident_id:
        return None
    for mission in store.list_missions(limit=200):
        mission_id = str(getattr(mission, "mission_id", "") or "")
        if not mission_id:
            continue
        for incident in store.incidents_for(mission_id, limit=200):
            if str(incident.get("incident_id") or "") == incident_id:
                return mission_id, incident
    return None


def evidence_bundle(
    store: Any, engine: Any, mission_id: str
) -> dict[str, Any] | None:
    """A mission's incidents and recovery receipts, projected from existing data.

    Mirrors ``/voiceos/missions/{id}/receipts`` (the receipt builder and the same
    bounded attempt list) and ``/voiceos/missions/{id}/incidents``, but returns a
    single, allowlisted bundle instead of two endpoints. ``None`` when the mission
    does not exist, so the route can answer 404 without guessing.

    Receipts are built with the same :func:`actionmesh.core.audit.recovery_receipt.build`
    the existing route uses; an attempt whose outcome cannot be attributed lands in
    ``unavailable`` with its reason rather than a hollow receipt.
    """
    if store is None:
        return None
    loaded = store.get_mission(mission_id)
    if loaded is None:
        return None
    mission, _due = loaded
    from actionmesh.core.audit.recovery_receipt import MissingRecord, build

    incidents = [incident_view(item) for item in store.incidents_for(mission_id, limit=20)]

    receipts: list[dict[str, Any]] = []
    unavailable: list[dict[str, str]] = []
    for attempt in store.attempts_for(mission_id, limit=50):
        approval = None
        action_id = str(attempt.get("action_id") or "")
        if action_id and hasattr(store, "action_binding"):
            with contextlib.suppress(Exception):
                approval = store.action_binding(action_id)
        execution = (
            engine.record(str(attempt.get("execution_id")))
            if attempt.get("execution_id") and engine is not None
            else None
        )
        try:
            receipt = build(
                mission=mission, attempt=attempt, execution=execution, approval=approval
            )
        except MissingRecord as exc:
            unavailable.append({
                "attempt_id": str(attempt.get("attempt_id") or ""),
                "reason": str(exc),
            })
            continue
        receipts.append(receipt.as_dict())

    return {
        "contract_version": BRIDGE_CONTRACT_VERSION,
        "mission_id": mission_id,
        "mission": {
            "mission_id": mission_id,
            "objective": str(getattr(mission, "objective", "") or ""),
            "state": str(getattr(getattr(mission, "state", None), "value", "") or ""),
            "verdict": str(getattr(getattr(mission, "verdict", None), "value", "") or ""),
            "verdict_at": getattr(mission, "verdict_at", None),
        },
        "incidents": incidents,
        "receipts": receipts,
        "unavailable": unavailable,
        # A receipt binds an attempt to independent observations; it is not the
        # executor certifying itself, and this bundle does not turn it into a success.
        "verification": {
            "executor_certifies_itself": False,
            "note": "observations re-read the world; an unattributed attempt is reported, not vouched for",
        },
    }


__all__ = [
    "API_CONTRACT",
    "BRIDGE_CONTRACT_VERSION",
    "OPERATIONS",
    "UnsupportedContractVersion",
    "check_contract_version",
    "contract_descriptor",
    "evidence_bundle",
    "find_incident",
    "incident_view",
]
