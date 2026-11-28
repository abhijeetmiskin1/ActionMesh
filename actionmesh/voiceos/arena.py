"""AgentArena — roles that propose, and a supervisor that decides which proposal wins.

This is not a second orchestrator. The pipeline stays: one planner, one registry, one
policy engine, one executor, one approval system. What a multi-agent feature adds is a
way to get *several* proposals about the same problem and pick between them, without
any of the proposers gaining the ability to act.

The two hard rules, which the types enforce rather than document:

* **A specialist is a function, not a process with authority.** A role is handed a
  bounded request and returns *claims* — statements with evidence attached. It is not
  given a policy context, a credential, an engine, or the ability to run anything. Its
  whole output is text it must justify.
* **Arbitration is deterministic and evidence-weighted, not a vote.** Two agents that
  agree are not two pieces of evidence if they read the same source. The supervisor
  therefore counts *distinct evidence*, and a claim with no evidence never wins
  against one with it, no matter how many roles repeat it.

Conflict, not consensus, is the interesting case. When two roles disagree the arena
does not average them: it reports the disagreement with each side's evidence so a
person (or the approval gate) sees *why* they differ, because a quietly-resolved
conflict is exactly how a confident wrong answer gets through.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from enum import StrEnum
from typing import Any


class Role(StrEnum):
    """The specialist roles a mission can call on.

    Nine is a ceiling, not a default: a mission activates the roles its problem needs,
    and creating one costs nothing (see :class:`~actionmesh.voiceos.mission_budget`).
    Names are stable so a client can render a role without knowing this build's set.
    """

    PLANNER = "planner"
    EXPLORER = "explorer"
    DIAGNOSTICIAN = "diagnostician"
    CRITIC = "critic"
    VERIFIER = "verifier"
    SECURITY = "security"
    RESEARCHER = "researcher"
    SYNTHESIZER = "synthesizer"
    COORDINATOR = "coordinator"


@dataclass(frozen=True)
class Claim:
    """One specialist's assertion, with the evidence it rests on.

    ``evidence`` holds refs the arena can count distinct — an execution id, a file
    path, a log line offset. A claim with an empty tuple is an *opinion*, and the
    arbitration below ranks it below any claim that cites something observable.
    """

    role: Role
    statement: str
    #: Distinct things that support the statement. Two roles citing the same one are
    #: one piece of evidence, which is why these are compared as a set, not summed.
    evidence: tuple[str, ...] = ()

    @property
    def supported(self) -> bool:
        return bool(self.evidence)

    def as_dict(self) -> dict[str, Any]:
        return {
            "role": self.role.value,
            "statement": self.statement,
            "evidence": list(self.evidence),
            "supported": self.supported,
        }


@dataclass
class Proposal:
    """A role's contribution to one mission, before arbitration.

    ``claims`` may conflict with another role's. ``notes`` is where a role says what
    it *could not* establish, which is the part a naive consensus would throw away and
    the part a reader most needs.
    """

    role: Role
    claims: tuple[Claim, ...] = ()
    notes: tuple[str, ...] = ()

    def as_dict(self) -> dict[str, Any]:
        return {
            "role": self.role.value,
            "claims": [claim.as_dict() for claim in self.claims],
            "notes": list(self.notes),
        }


class Verdict(StrEnum):
    """What the arena concluded about one contested statement."""

    AGREED = "agreed"
    CONFLICTING = "conflicting"
    UNSUPPORTED = "unsupported"


@dataclass(frozen=True)
class Resolution:
    verdict: Verdict
    statement: str = ""
    winners: tuple[str, ...] = field(default_factory=tuple)
    dissenters: tuple[str, ...] = field(default_factory=tuple)
    evidence: tuple[str, ...] = field(default_factory=tuple)
    reason: str = ""

    def as_dict(self) -> dict[str, Any]:
        return {
            "verdict": self.verdict.value,
            "statement": self.statement,
            "winners": list(self.winners),
            "dissenters": list(self.dissenters),
            "evidence": list(self.evidence),
            "reason": self.reason,
        }


def arbitrate(proposals: tuple[Proposal, ...]) -> tuple[Resolution, ...]:
    """Resolve the proposals into one resolution per contested statement.

    The rules, in order:

    * group claims by their normalised statement, so "the port is closed" and "the
      port is closed." are the same contention;
    * for each group, count **distinct evidence**: citations shared by several roles
      count once, because otherwise agreement among agents reading one source would
      outrank a single agent reading another;
    * a group where every claim is supported and the support is the same resolves
      ``AGREED``; support that *differs* resolves ``CONFLICTING`` even when the
      statements match, because two claims resting on different facts are not the
      same finding;
    * a group whose claims all lack evidence resolves ``UNSUPPORTED`` and is reported
      as such rather than promoted to a decision.

    Nothing here runs an action or grants anything. The output is a list of
    resolutions for a caller — or a human — to act on through the ordinary pipeline.
    """
    groups: dict[str, list[Claim]] = {}
    for proposal in proposals:
        for claim in proposal.claims:
            groups.setdefault(_normalise(claim.statement), []).append(claim)

    resolutions: list[Resolution] = []
    for _, claims in groups.items():
        supported = [claim for claim in claims if claim.supported]
        # Roles that asserted the same thing without citing anything. They must not be
        # folded into the resolution as though they had never spoken: a reader who sees
        # only the supported roles would believe the question was settled by everyone,
        # when part of the agreement was pure assertion. They ride along as dissent —
        # or, when nobody cited anything, as the whole verdict.
        unsupported = [claim for claim in claims if not claim.supported]
        if not supported:
            resolutions.append(Resolution(
                verdict=Verdict.UNSUPPORTED,
                statement=claims[0].statement,
                dissenters=tuple(claim.role.value for claim in claims),
                reason="every role asserted this without citing anything observable",
            ))
            continue
        evidence: list[str] = []
        for claim in supported:
            for ref in claim.evidence:
                if ref not in evidence:
                    evidence.append(ref)
        # A contest is real when the *evidence sets* disagree, not the wording. Two
        # roles that read the same file and concluded the same thing are one finding.
        sets = {frozenset(claim.evidence) for claim in supported}
        unsupported_roles = tuple(claim.role.value for claim in unsupported)
        if len(sets) == 1:
            resolutions.append(Resolution(
                verdict=Verdict.AGREED,
                statement=supported[0].statement,
                winners=tuple(claim.role.value for claim in supported),
                dissenters=unsupported_roles,
                evidence=tuple(evidence),
                reason=(
                    f"{len(supported)} role(s) cite the same {len(evidence)} source(s)"
                    + (
                        f"; {len(unsupported_roles)} asserted it without evidence"
                        if unsupported_roles
                        else ""
                    )
                ),
            ))
        else:
            resolutions.append(Resolution(
                verdict=Verdict.CONFLICTING,
                statement=supported[0].statement,
                winners=(supported[0].role.value,),
                dissenters=tuple(claim.role.value for claim in supported[1:])
                + unsupported_roles,
                evidence=tuple(evidence),
                reason=(
                    "the roles cite different sources, so this is a real disagreement "
                    "rather than agreement — it is reported, not averaged"
                    + (
                        f"; {len(unsupported_roles)} asserted it without evidence"
                        if unsupported_roles
                        else ""
                    )
                ),
            ))
    return tuple(resolutions)


def _normalise(statement: str) -> str:
    """Fold case and trailing punctuation so the same finding groups together."""
    return " ".join(statement.split()).strip().rstrip(".!?").lower()


__all__ = [
    "Claim",
    "Proposal",
    "Resolution",
    "Role",
    "Verdict",
    "arbitrate",
]
