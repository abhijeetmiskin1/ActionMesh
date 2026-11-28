"""Typed specialist findings — what a role concluded, and what it may influence.

A finding is not a claim in a chat transcript. It names the resource it is about, the
evidence for and against it, what it could not check, and — when it has one — a
*proposed* action. That proposal is the part that needs care: a specialist that can
suggest an action is useful, and a specialist that can cause one is a second
authority.

So a proposed action is held as an untrusted tuple of ``(type, parameters)``, and the
only thing that may promote it to a real step is
:func:`actionmesh.voiceos.findings.eligible_proposal`, which asks the registry and the
policy engine. Confidence never promotes anything: a finding marked ``high`` whose
action names a capability this deployment does not register is not eligible, and a
finding marked ``low`` whose action the registry knows and policy permits is — because
the decision is about authority, not belief.

This is what lets findings *influence* planning without *being* authority: the planner
may use them to rank candidates, ask a follow-up question, or attach a proposed
diagnostic step, and every resulting action still passes through the original pipeline.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from enum import StrEnum
from typing import Any

from actionmesh.protocol.models import RiskLevel


class Confidence(StrEnum):
    """How much the evidence supports a finding — a category, not a probability.

    A model's "0.87 confidence" is not a measured frequency, and presenting it as one
    is how a guess acquires the appearance of a statistic. These four categories say
    what kind of support exists instead.
    """

    #: Directed evidence from a check that was actually run.
    OBSERVED = "observed"
    #: The role's reasoning over evidence it was given, unchecked.
    INFERRED = "inferred"
    #: Evidence exists on both sides and they disagree.
    CONTESTED = "contested"
    #: The role could not check; it is saying what it would look at.
    UNKNOWN = "unknown"


class FindingStatus(StrEnum):
    PROPOSED = "proposed"
    SUPPORTED = "supported"
    CONTRADICTED = "contradicted"
    CONFIRMED = "confirmed"
    UNRESOLVED = "unresolved"


@dataclass(frozen=True)
class ProposedAction:
    """An action a finding suggests. Untrusted until the registry and policy agree."""

    type: str
    parameters: dict[str, Any] = field(default_factory=dict)

    def as_dict(self) -> dict[str, Any]:
        return {"type": self.type, "parameters": dict(self.parameters)}


@dataclass(frozen=True)
class Finding:
    """One specialist's structured conclusion about one resource.

    ``evidence`` and ``contradicting`` are identifiers the finding cites, never the
    content itself: a finding travels to a planner, a UI and possibly a model, and
    pasting a log excerpt into it would move that content across every one of those
    boundaries. ``missing`` is the part most merge-ups drop and a reader most needs —
    what would have settled the question.
    """

    finding_id: str
    role: str
    claim: str
    resource: str = ""
    evidence: tuple[str, ...] = ()
    contradicting: tuple[str, ...] = ()
    missing: tuple[str, ...] = ()
    #: A check that would discriminate between hypotheses. Not an action to take
    #: without the usual authorization; it is a proposal like any other.
    diagnostic: ProposedAction | None = None
    #: A repair the finding suggests. Held to exactly the same standard as
    #: ``diagnostic``, because "this would fix it" is not permission to fix it.
    repair: ProposedAction | None = None
    confidence: Confidence = Confidence.UNKNOWN
    status: FindingStatus = FindingStatus.PROPOSED
    privacy: str = "internal"
    at: str = ""

    @property
    def supported(self) -> bool:
        """Whether the finding cites anything observable.

        A finding with no evidence is an opinion. It is kept — an unsupported claim
        from a security reviewer is worth *seeing* — but it must not rank above one
        that cites a check, and it must never promote an action.
        """
        return bool(self.evidence) and not self.contradicting

    def as_dict(self) -> dict[str, Any]:
        return {
            "finding_id": self.finding_id,
            "role": self.role,
            "claim": self.claim,
            "resource": self.resource,
            "evidence": list(self.evidence),
            "contradicting": list(self.contradicting),
            "missing": list(self.missing),
            "diagnostic": self.diagnostic.as_dict() if self.diagnostic else None,
            "repair": self.repair.as_dict() if self.repair else None,
            "confidence": self.confidence.value,
            "status": self.status.value,
            "privacy": self.privacy,
            "supported": self.supported,
            "at": self.at,
        }

    @staticmethod
    def from_dict(raw: dict[str, Any]) -> Finding:
        def action(value: Any) -> ProposedAction | None:
            if not isinstance(value, dict):
                return None
            action_type = str(value.get("type") or "").strip()
            if not action_type:
                return None
            params = value.get("parameters")
            return ProposedAction(action_type, dict(params) if isinstance(params, dict) else {})

        def enum(cls: Any, value: Any, default: Any) -> Any:
            try:
                return cls(str(value or default.value))
            except ValueError:
                return default

        return Finding(
            finding_id=str(raw.get("finding_id") or ""),
            role=str(raw.get("role") or ""),
            claim=str(raw.get("claim") or "")[:400],
            resource=str(raw.get("resource") or ""),
            evidence=tuple(str(item)[:200] for item in raw.get("evidence") or []),
            contradicting=tuple(str(item)[:200] for item in raw.get("contradicting") or []),
            missing=tuple(str(item)[:200] for item in raw.get("missing") or []),
            diagnostic=action(raw.get("diagnostic")),
            repair=action(raw.get("repair")),
            confidence=enum(Confidence, raw.get("confidence"), Confidence.UNKNOWN),
            status=enum(FindingStatus, raw.get("status"), FindingStatus.PROPOSED),
            privacy=str(raw.get("privacy") or "internal"),
            at=str(raw.get("at") or ""),
        )


@dataclass(frozen=True)
class Eligibility:
    """Whether a proposed action may become a real step, and why not when it may not."""

    eligible: bool
    action_type: str = ""
    reason: str = ""

    def as_dict(self) -> dict[str, Any]:
        return {"eligible": self.eligible, "action_type": self.action_type, "reason": self.reason}


def eligible_proposal(
    action: ProposedAction | None,
    *,
    known: Any,
    definition_for: Any = None,
) -> Eligibility:
    """Whether a finding's proposed action may be offered to the planner.

    Three refusals, in order:

    * no action — nothing to consider;
    * a capability this deployment does not register — a specialist that invents an
      action is proposing something the registry cannot run, whatever it says about
      confidence;
    * an action declared ``CRITICAL`` — those need per-``action_id`` approval and must
      reach the pipeline from a plan the user reviewed, not from a finding.

    Passing this does **not** authorize anything. It means the action is a candidate;
    the policy engine still decides, and the executor still re-resolves it.
    """
    if action is None:
        return Eligibility(False, reason="the finding proposes no action")
    action_type = str(action.type or "").strip()
    if not action_type:
        return Eligibility(False, reason="the proposed action has no type")
    if not known(action_type):
        return Eligibility(
            False,
            action_type=action_type,
            reason=f"{action_type!r} is not a capability this deployment registers",
        )
    if definition_for is not None:
        # The registry raises for an unknown name rather than returning None. `known`
        # above should have caught that, but a caller may pass a lookup with different
        # semantics, and a raise here would abort a whole consultation over one bad
        # proposal. Treat any lookup failure as "cannot establish its risk", which is
        # not the same as "safe".
        try:
            definition = definition_for(action_type)
        except Exception:
            return Eligibility(
                False,
                action_type=action_type,
                reason=f"the definition of {action_type!r} could not be read, so its risk "
                "cannot be established",
            )
        if definition is not None and definition.risk_level is RiskLevel.CRITICAL:
            return Eligibility(
                False,
                action_type=action_type,
                reason=(
                    f"{action_type} is CRITICAL and needs approval of the exact action; "
                    "it cannot be proposed from a finding"
                ),
            )
    return Eligibility(True, action_type=action_type, reason="")


__all__ = [
    "Confidence",
    "Eligibility",
    "Finding",
    "FindingStatus",
    "ProposedAction",
    "eligible_proposal",
]
