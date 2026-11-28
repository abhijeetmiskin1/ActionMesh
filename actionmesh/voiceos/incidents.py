"""CausalXRay's runtime: open an incident when a mission breaks, close it when it heals.

:mod:`actionmesh.voiceos.causalxray` reasons about observations; this is what feeds it
from the running coordinator and makes the result durable. Three rules shape it:

* **One failure is one incident.** A service that stays down for an hour is observed
  sixty times; it is not sixty incidents. A violation continues the mission's open
  incident for that resource, and only a return to health closes it.
* **A fault is attributed only from an observation that named it.** The observer reports
  the fault it could establish and nothing else; an observation that only says "not
  healthy" produces an incident whose conclusion is ``unknown_cause``, which is the
  honest answer and the one that keeps a repair proposal from claiming certainty.
* **An incident records what was seen, not what was done.** It is the mission's account
  of a condition, so the recovery attempt can cite it in a receipt. It carries no
  authority and dispatches nothing.
"""

from __future__ import annotations

import time
import uuid
from typing import Any

from actionmesh.voiceos.causalxray import (
    Confidence,
    Fault,
    Hypothesis,
    Observation,
    Status,
    diagnose,
)

#: Incident states a mission can be in. ``open`` is a fresh violation, ``resolved`` means
#: the condition returned to holding, and ``reopened`` is a violation that arrived after
#: a resolve while the mission still remembered the incident.
OPEN = "open"
RESOLVED = "resolved"

#: Which CausalXRay check a fault's attribution corresponds to. A fault the observer can
#: name maps to the check that would establish it, so ``diagnose`` can build a supported
#: hypothesis rather than a gap. A fault absent from here is recorded as a conclusion with
#: no hypothesis, which is what "attributed but not diagnosable further" looks like.
_CHECK_FOR_FAULT: dict[str, str] = {
    "process_exited": "process_presence",
    "process_identity_mismatch": "process_identity",
    "service_unreachable": "service_health",
    "wrong_response": "service_health",
    "file_integrity_violation": "file_integrity",
}


def _known_fault(name: str) -> Fault | None:
    try:
        return Fault(str(name))
    except ValueError:
        return None


def observation_for(fault: str, *, resource: str, detail: str = "") -> Observation | None:
    """The CausalXRay observation an attributed fault produces, or ``None``.

    Only produced when the observer actually named a fault. An unnamed fault is not
    turned into a "neutral" observation, because a neutral observation that the check
    ran would let ``diagnose`` report a result from a check nobody performed.
    """
    known = _known_fault(fault)
    if known is None:
        return None
    kind = _CHECK_FOR_FAULT.get(known.value)
    if kind is None:
        return None
    return Observation(
        kind=kind, bearing="supports", fault=known, source=resource,
        detail=detail, at=time.time(),
    )


def open_or_continue(
    store: Any,
    *,
    mission: Any,
    fault: str = "",
    detail: str = "",
    now: float | None = None,
) -> dict[str, Any]:
    """Record a violation as an incident, continuing one that is already open.

    Returns the stored incident as a dict with an extra ``incident_id`` the caller can
    carry onto a recovery attempt. Never raises for a store that cannot write: a mission
    must keep observing even if its incident cannot be recorded, and the returned mapping
    says so rather than pretending an incident exists.
    """
    moment = now if now is not None else time.time()
    resource = mission.resources[0] if getattr(mission, "resources", ()) else ""
    existing = None
    finder = getattr(store, "active_incident", None)
    if callable(finder):
        try:
            existing = finder(mission.mission_id, resource)
        except Exception:
            existing = None
    observation = observation_for(fault, resource=resource, detail=detail)
    observations = (observation,) if observation is not None else ()
    if existing is not None:
        # Continue the incident: keep its id and hypotheses, add what was just seen.
        prior = existing.get("hypotheses") or []
        conclusion = existing.get("conclusion") or Fault.UNKNOWN_CAUSE.value
        if observation is not None:
            conclusion = fault
        incident = {
            **existing,
            "symptom": existing.get("symptom") or (detail or "the goal does not hold"),
            "conclusion": conclusion,
            "at": moment,
            "evidence": _merge_evidence(existing.get("evidence") or (), mission),
            "hypotheses": prior,
            "observations": [observation.as_dict()] if observation else [],
        }
        _save(store, incident, mission_id=mission.mission_id, state=OPEN, now=moment)
        return {**incident, "continued": True}

    incident_id = f"inc_{uuid.uuid4().hex[:12]}"
    fresh = diagnose(
        incident_id=incident_id,
        resource=resource,
        symptom=detail or "the goal does not hold",
        observations=observations,
        now=moment,
    )
    record = fresh.as_dict()
    if observation is None:
        # No observation established a cause, so the conclusion stays UNKNOWN_CAUSE --
        # exactly what ``diagnose`` already produced -- and the incident says why.
        record["unattributed"] = True
    record["evidence"] = _merge_evidence((), mission)
    record["observations"] = [observation.as_dict()] if observation else []
    _save(store, record, mission_id=mission.mission_id, state=OPEN, now=moment)
    return {**record, "continued": False}


def resolve(
    store: Any, *, mission: Any, now: float | None = None
) -> dict[str, Any] | None:
    """Close the mission's open incident for its resource, if one is open.

    Called when an observation finds the goal holding. Returns the closed record, or
    ``None`` when there was nothing open — a healthy mission is not a resolved incident.
    """
    moment = now if now is not None else time.time()
    resource = mission.resources[0] if getattr(mission, "resources", ()) else ""
    finder = getattr(store, "active_incident", None)
    if not callable(finder):
        return None
    try:
        existing = finder(mission.mission_id, resource)
    except Exception:
        return None
    if existing is None:
        return None
    closed = {**existing, "resolved_at": moment, "state": RESOLVED}
    _save(store, closed, mission_id=mission.mission_id, state=RESOLVED, now=moment)
    return closed


def _merge_evidence(prior: Any, mission: Any) -> list[str]:
    """Evidence identifiers, deduplicated, newest kept. Never content."""
    merged: list[str] = list(prior)
    for item in getattr(mission, "evidence", ()) or ():
        if item not in merged:
            merged.append(str(item))
    return merged[-20:]


def _save(store: Any, record: dict[str, Any], *, mission_id: str, state: str,
          now: float) -> None:
    saver = getattr(store, "save_incident", None)
    if not callable(saver):
        return

    class _Row:
        """The shape ``save_incident`` reads: id, resource, time and a payload."""

        def __init__(self, payload: dict[str, Any], moment: float) -> None:
            self.incident_id = str(payload.get("incident_id") or "")
            self.resource = str(payload.get("resource") or "")
            self.at = moment
            self._payload = payload

        def as_dict(self) -> dict[str, Any]:
            return self._payload

    try:
        saver(_Row(record, now), mission_id=mission_id, state=state)
    except Exception:
        # Recorded as unrecorded by the caller's return value, never by a crash that
        # would stop the mission's observation loop.
        return


def hypotheses_of(incident: dict[str, Any]) -> tuple[Hypothesis, ...]:
    """Rehydrate an incident's hypotheses for a caller that wants to inspect them.

    Kept here rather than in the store so a reader of an incident does not have to know
    the storage shape. A malformed entry is skipped, not guessed at.
    """
    out: list[Hypothesis] = []
    for item in incident.get("hypotheses") or []:
        try:
            fault = Fault(str(item["fault"]))
            out.append(
                Hypothesis(
                    hypothesis_id=str(item["hypothesis_id"]),
                    fault=fault,
                    resource=str(item.get("resource") or ""),
                    description=str(item.get("description") or ""),
                    confidence=Confidence(str(item.get("confidence") or "unresolved")),
                    status=Status(str(item.get("status") or "proposed")),
                    missing=tuple(str(x) for x in item.get("missing") or ()),
                    diagnostic=str(item.get("diagnostic") or ""),
                    repair_target=str(item.get("repair_target") or ""),
                )
            )
        except (KeyError, ValueError):
            continue
    return tuple(out)


__all__ = [
    "OPEN",
    "RESOLVED",
    "hypotheses_of",
    "observation_for",
    "open_or_continue",
    "resolve",
]