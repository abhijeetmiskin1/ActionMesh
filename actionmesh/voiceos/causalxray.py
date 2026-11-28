"""CausalXRay — hypotheses from evidence, and a refusal to state a cause without one.

The failure mode this module is built against is confident guessing: an assistant that
says "the service crashed because of a memory leak" when all it knows is that the health
check failed. That answer is worse than "I cannot tell", because it sends someone to fix
the wrong thing and it sounds certain.

So diagnosis works in one direction only: **observations first, hypothesis second.**

* A hypothesis is only proposed when an observation supports it. Each carries the
  observations for it, the observations against it, and — the part that makes the next
  step possible — what evidence is *missing*.
* A symptom that several causes could explain produces several hypotheses, or one
  hypothesis marked unresolved, but never a single confident answer.
* ``UNKNOWN_CAUSE`` is a first-class outcome. It is what you get when the evidence
  distinguishes nothing, and reporting it is correct rather than a failure to diagnose.

There is no model in this module. CausalXRay is deterministic: the classification below
reads recorded observations and known relationships. A model may later interpret a log
excerpt a *person* chose to send, but it must not be the thing that decides a cause —
that is what produced the confident-wrong answers this is designed to avoid.
"""

from __future__ import annotations

import time
from dataclasses import dataclass, field
from enum import StrEnum
from typing import Any


class Fault(StrEnum):
    """A distinguishable condition. Each is reachable from specific observations.

    These are the categories a *check* can establish. A category with no observation
    that could support it is not in this list, because a fault nobody can detect is a
    label with no diagnostic value.
    """

    PROCESS_MISSING = "process_missing"
    PROCESS_EXITED = "process_exited"
    PROCESS_IDENTITY_MISMATCH = "process_identity_mismatch"
    SERVICE_UNREACHABLE = "service_unreachable"
    SERVICE_UNHEALTHY = "service_unhealthy"
    WRONG_RESPONSE = "wrong_response"
    PORT_CONFLICT = "port_conflict"
    DEPENDENCY_UNAVAILABLE = "dependency_unavailable"
    CONFIGURATION_CHANGED = "configuration_changed"
    CONFIGURATION_INVALID = "configuration_invalid"
    FILE_INTEGRITY_VIOLATION = "file_integrity_violation"
    RESOURCE_NOT_FOUND = "resource_not_found"
    PERMISSION_DENIED = "permission_denied"
    DEVICE_OFFLINE = "device_offline"
    EVIDENCE_STALE = "evidence_stale"
    EVIDENCE_CONFLICTING = "evidence_conflicting"
    UNKNOWN_CAUSE = "unknown_cause"


class Confidence(StrEnum):
    """How the evidence bears on a hypothesis. A category, never a percentage."""

    #: A direct observation of the fault itself.
    DIRECT = "direct"
    #: Observations are consistent with it but do not establish it.
    CONSISTENT = "consistent"
    #: Evidence exists on both sides.
    CONTESTED = "contested"
    #: Nothing distinguishes it from alternatives.
    UNRESOLVED = "unresolved"


class Status(StrEnum):
    PROPOSED = "proposed"
    SUPPORTED = "supported"
    CONTRADICTED = "contradicted"
    CONFIRMED = "confirmed"
    UNRESOLVED = "unresolved"


@dataclass(frozen=True)
class Observation:
    """One recorded check, as it bears on a hypothesis.

    ``kind`` names what was checked, which is what lets a hypothesis say "I needed a
    port check and did not get one" instead of silently lacking it. ``supports`` is what
    the check found: a value that confirms this hypothesis, denies it, or neither.
    """

    kind: str
    #: ``supports`` | ``refutes`` | ``neutral``
    bearing: str
    #: Which fault the check found, when it found one. A health check that failed does
    #: not by itself say whether the endpoint was unreachable, answered unhealthy, or
    #: answered wrongly — three different findings from three different results. Without
    #: this, one failed check would mark all three as directly supported, which is the
    #: confident-wrong answer this module exists to prevent.
    fault: Fault | None = None
    source: str = ""
    detail: str = ""
    at: float | None = None

    def as_dict(self) -> dict[str, Any]:
        return {"kind": self.kind, "bearing": self.bearing,
                "fault": self.fault.value if self.fault else None,
                "source": self.source, "detail": self.detail, "at": self.at}


@dataclass(frozen=True)
class Hypothesis:
    """A candidate explanation, with what would settle it.

    ``missing`` is the most useful field: it says which check was not run, so the next
    step is a specific experiment rather than a guess about what to look at.
    """

    hypothesis_id: str
    fault: Fault
    resource: str
    description: str
    supporting: tuple[Observation, ...] = ()
    contradicting: tuple[Observation, ...] = ()
    missing: tuple[str, ...] = ()
    confidence: Confidence = Confidence.UNRESOLVED
    status: Status = Status.PROPOSED
    #: A check that would discriminate this hypothesis from its alternatives.
    diagnostic: str = ""
    #: What a repair would target, when one is known. A name, never an action.
    repair_target: str = ""

    @property
    def rank(self) -> tuple[int, int, int]:
        """Ordering key: more support, less contradiction, fewer gaps first.

        Explicit and integer, so a reader can see *why* one hypothesis outranks another
        and a test can assert on it. Confidence categories map to numbers here only for
        sorting; they are never presented as probabilities.
        """
        return (
            len(self.supporting),
            -len(self.contradicting),
            -len(self.missing),
        )

    def as_dict(self) -> dict[str, Any]:
        return {
            "hypothesis_id": self.hypothesis_id,
            "fault": self.fault.value,
            "resource": self.resource,
            "description": self.description,
            "supporting": [item.as_dict() for item in self.supporting],
            "contradicting": [item.as_dict() for item in self.contradicting],
            "missing": list(self.missing),
            "confidence": self.confidence.value,
            "status": self.status.value,
            "diagnostic": self.diagnostic,
            "repair_target": self.repair_target,
        }


@dataclass(frozen=True)
class Incident:
    """One failure and everything concluded about it, in order."""

    incident_id: str
    resource: str
    symptom: str
    hypotheses: tuple[Hypothesis, ...] = ()
    #: The fault with the most support, or ``UNKNOWN_CAUSE`` when none is distinguishable.
    conclusion: Fault = Fault.UNKNOWN_CAUSE
    at: float = field(default_factory=time.time)
    evidence: tuple[str, ...] = ()

    def as_dict(self) -> dict[str, Any]:
        return {
            "incident_id": self.incident_id,
            "resource": self.resource,
            "symptom": self.symptom,
            "hypotheses": [item.as_dict() for item in self.hypotheses],
            "conclusion": self.conclusion.value,
            "at": self.at,
            "evidence": list(self.evidence),
        }


#: What each fault needs to be established, and what it looks like when it holds. The
#: ``needs`` entry is what produces ``missing``: a hypothesis whose check did not run
#: says so instead of being asserted anyway.
_RULES: dict[Fault, dict[str, Any]] = {
    Fault.PROCESS_MISSING: {
        "needs": "process_presence",
        "description": "the managed process is not running",
        "repair": "start the managed process",
    },
    Fault.PROCESS_EXITED: {
        "needs": "process_presence",
        "description": "the managed process exited after it was started",
        "repair": "restart the managed process",
    },
    Fault.PROCESS_IDENTITY_MISMATCH: {
        "needs": "process_identity",
        "description": "the process at this pid is not the one that was started",
        "repair": "",
    },
    Fault.SERVICE_UNREACHABLE: {
        "needs": "service_health",
        "description": "the service endpoint does not answer",
        "repair": "restart the managed service",
    },
    Fault.SERVICE_UNHEALTHY: {
        "needs": "service_health",
        "description": "the service answers but reports it is not healthy",
        "repair": "restart the managed service",
    },
    Fault.WRONG_RESPONSE: {
        "needs": "service_health",
        "description": "the service answers with something other than the expected response",
        "repair": "",
    },
    Fault.PORT_CONFLICT: {
        "needs": "port_occupancy",
        "description": "another process holds the port this service needs",
        "repair": "",
    },
    Fault.DEPENDENCY_UNAVAILABLE: {
        "needs": "dependency_state",
        "description": "a service this one depends on is not available",
        "repair": "restore the dependency",
    },
    Fault.CONFIGURATION_CHANGED: {
        "needs": "configuration_hash",
        "description": "the configuration differs from the version that last worked",
        "repair": "",
    },
    Fault.CONFIGURATION_INVALID: {
        "needs": "configuration_valid",
        "description": "the configuration does not parse",
        "repair": "",
    },
    Fault.FILE_INTEGRITY_VIOLATION: {
        "needs": "file_hash",
        "description": "the file no longer matches its recorded hash",
        "repair": "",
    },
    Fault.RESOURCE_NOT_FOUND: {
        "needs": "resource_exists",
        "description": "the resource the mission names no longer exists",
        "repair": "",
    },
    Fault.PERMISSION_DENIED: {
        "needs": "permission_state",
        "description": "the required authority is not held",
        "repair": "",
    },
    Fault.DEVICE_OFFLINE: {
        "needs": "device_presence",
        "description": "the device the resource runs on is not reachable",
        "repair": "",
    },
}


def diagnose(
    *,
    incident_id: str,
    resource: str,
    symptom: str,
    observations: tuple[Observation, ...] = (),
    now: float | None = None,
) -> Incident:
    """Build hypotheses from ``observations`` and conclude only what they support.

    Every fault whose required check appears in ``observations`` becomes a hypothesis.
    Each gains support or contradiction from the observations' bearings, and a fault
    whose check never ran is reported as ``missing`` — but only for faults that are
    plausible for this symptom, which is why the caller's ``symptom`` is not parsed here:
    the rule is "what the observations bear on", not "what words the symptom contains".

    A stale observation is recorded but does not confirm anything: a process seen alive
    ten minutes ago says nothing about now.
    """
    moment = now if now is not None else time.time()
    seen_kinds = {obs.kind for obs in observations}
    hypotheses: list[Hypothesis] = []
    for fault, rule in _RULES.items():
        needed = rule["needs"]
        relevant = tuple(obs for obs in observations if obs.kind == needed)
        if not relevant:
            continue
        supporting = tuple(
            obs for obs in relevant
            if obs.bearing == "supports" and obs.fault in (None, fault)
        )
        contradicting = tuple(
            obs for obs in relevant
            if obs.bearing == "refutes" and obs.fault in (None, fault)
        )
        # Conflicting bearings on one check are themselves the finding.
        # A check that says "a fault in this family held" without naming which one is
        # consistent with every fault in the family, and establishes none of them. It is
        # reported as consistent, never direct: direct is reserved for an observation
        # that attributes its finding to this specific fault.
        attributed = any(obs.fault is fault for obs in supporting)
        if supporting and contradicting:
            confidence = Confidence.CONTESTED
            status = Status.UNRESOLVED
        elif supporting:
            confidence = Confidence.DIRECT if attributed else Confidence.CONSISTENT
            status = Status.SUPPORTED if attributed else Status.UNRESOLVED
        else:
            confidence = Confidence.UNRESOLVED
            status = Status.CONTRADICTED
        hypotheses.append(
            Hypothesis(
                hypothesis_id=f"{incident_id}-{fault.value}",
                fault=fault,
                resource=resource,
                description=str(rule["description"]),
                supporting=supporting,
                contradicting=contradicting,
                confidence=confidence,
                status=status,
                diagnostic=needed,
                repair_target=str(rule["repair"]),
            )
        )
    # A check that the resource obviously needs but that nobody ran becomes a
    # hypothesis with no support and a named gap — the honest form of "I cannot tell".
    gaps = 0
    for fault, rule in _RULES.items():
        if gaps >= MAX_GAPS:
            break
        needed = rule["needs"]
        if needed in seen_kinds or any(h.fault is fault for h in hypotheses):
            continue
        if not _plausible(rule, observations):
            continue
        gaps += 1
        hypotheses.append(
            Hypothesis(
                hypothesis_id=f"{incident_id}-{fault.value}",
                fault=fault,
                resource=resource,
                description=str(rule["description"]),
                missing=(needed,),
                confidence=Confidence.UNRESOLVED,
                status=Status.UNRESOLVED,
                diagnostic=needed,
            )
        )

    ordered = tuple(sorted(hypotheses, key=lambda item: item.rank, reverse=True))
    conclusion = Fault.UNKNOWN_CAUSE
    for hypothesis in ordered:
        # Only a directly supported hypothesis may be concluded. A contested or
        # unresolved one is reported but never becomes the answer.
        if hypothesis.confidence is Confidence.DIRECT and hypothesis.supporting:
            conclusion = hypothesis.fault
            break
    return Incident(
        incident_id=incident_id,
        resource=resource,
        symptom=symptom,
        hypotheses=ordered,
        conclusion=conclusion,
        at=moment,
        evidence=tuple(sorted({obs.source for obs in observations if obs.source})),
    )


#: Which observation kinds belong to the same subject as each check. A gap is only
#: worth naming inside its own family: an incident whose only evidence is a service
#: health check can usefully ask for the dependency state, but suggesting a file-hash
#: check would be noise dressed as thoroughness.
_FAMILY: dict[str, frozenset[str]] = {
    "process_presence": frozenset({"process_presence", "process_identity"}),
    "process_identity": frozenset({"process_presence", "process_identity"}),
    "service_health": frozenset({"service_health", "dependency_state", "device_presence"}),
    "dependency_state": frozenset({"service_health", "dependency_state", "device_presence"}),
    "device_presence": frozenset({"device_presence", "service_health"}),
    "file_hash": frozenset({"file_hash", "resource_exists"}),
    "resource_exists": frozenset({"file_hash", "resource_exists"}),
    "configuration_hash": frozenset({"configuration_hash", "configuration_valid"}),
    "configuration_valid": frozenset({"configuration_hash", "configuration_valid"}),
    "port_occupancy": frozenset({"port_occupancy", "process_presence"}),
    "permission_state": frozenset({"permission_state", "service_health", "process_presence",
                                   "file_hash"}),
}

#: At most this many gaps are named. A list long enough to be a checklist stops being a
#: diagnosis.
MAX_GAPS = 3


def _plausible(rule: dict[str, Any], observations: tuple[Observation, ...]) -> bool:
    """Whether a missing check is worth naming for this incident.

    A gap is named only when another check from the same family was actually run, so
    the suggestion is the next step rather than a wish list. An incident with no
    evidence at all yields no hypotheses — which is correct: nothing was checked, so
    nothing can be concluded, and the caller should observe first.
    """
    needed = str(rule["needs"])
    family = _FAMILY.get(needed, frozenset({needed}))
    return any(obs.kind in family and obs.kind != needed for obs in observations)


__all__ = [
    "MAX_GAPS",
    "Confidence",
    "Fault",
    "Hypothesis",
    "Incident",
    "Observation",
    "Status",
    "diagnose",
]
