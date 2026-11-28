"""GoalGuard — whether a bound goal is actually satisfied, from observation.

A bound goal (IC-3) states what success looks like. This module answers whether it
holds, and it answers it the one way the platform allows: by reading observations of
the goal's own condition, never by looking at what a step reported.

The distinction is the whole point. ``message.send`` returning 200 means the transport
accepted the call. It does not mean a message arrived. ``app_running`` is true only
when something looked at the process table and found the app. So every condition here
maps to an observation *kind* that some independent check produced, and a condition
with no observation is ``unknown`` — not met, not violated, just unanswered.

What this module will not do:

* it will not treat an action's success as evidence about the goal — the caller must
  supply a goal-level observation, and a missing one reads as unknown;
* it will not guess a ``file_exists`` for a path it was not given, or read the disk
  itself: observation is the agent's job, not the planner's, and doing it here would
  put OS access in a package that is forbidden it;
* it will not mark a goal satisfied on partial evidence. If one condition of three is
  observed true, the goal is ``unknown`` until the rest are answered, because "mostly
  succeeded" is not a state anyone can act on.
"""

from __future__ import annotations

from dataclasses import dataclass
from enum import StrEnum
from typing import Any

from actionmesh.voiceos.models import GoalBinding


class GoalOutcome(StrEnum):
    """Whether the goal holds.

    ``UNKNOWN`` is not a failure. It is the honest state of a goal whose condition
    nobody has observed yet, and it must never be folded into ``MET``.
    """

    MET = "met"
    VIOLATED = "violated"
    UNKNOWN = "unknown"
    #: Some conditions answered, some not. Reported apart from UNKNOWN so a reader can
    #: see the check made progress rather than never ran.
    PARTIAL = "partial"


@dataclass(frozen=True)
class ConditionObservation:
    """One reading of one success condition.

    ``kind`` must match the condition's ``kind``; an observation of ``app_running``
    says nothing about a ``file_exists`` condition. ``holds`` is the observation's
    verdict, and ``source`` names where it came from so a receipt can cite it.
    """

    kind: str
    holds: bool
    source: str = ""
    detail: str = ""

    def as_dict(self) -> dict[str, Any]:
        return {
            "kind": self.kind,
            "holds": self.holds,
            "source": self.source,
            "detail": self.detail,
        }


@dataclass(frozen=True)
class GoalVerdict:
    outcome: GoalOutcome
    #: One entry per condition, in order, with its observation or the reason it has none.
    checked: tuple[dict[str, Any], ...] = ()
    reason: str = ""

    @property
    def met(self) -> bool:
        return self.outcome is GoalOutcome.MET

    @property
    def answered(self) -> bool:
        """True when every condition has an observation, whatever it says."""
        return self.outcome in {GoalOutcome.MET, GoalOutcome.VIOLATED}

    def as_dict(self) -> dict[str, Any]:
        return {
            "outcome": self.outcome.value,
            "met": self.met,
            "answered": self.answered,
            "checked": [dict(item) for item in self.checked],
            "reason": self.reason,
        }


def evaluate(
    goal: GoalBinding | None,
    observations: tuple[ConditionObservation, ...],
) -> GoalVerdict:
    """Whether ``goal`` holds, from ``observations`` of its own conditions.

    Rules:

    * no goal, or a goal with no conditions, is ``UNKNOWN`` — there is nothing a
      check could confirm;
    * an observation whose ``kind`` matches no condition is ignored: it is evidence
      about something else, and counting it would let an unrelated probe mark a goal;
    * a condition with no matching observation is unanswered; if *every* condition is
      unanswered the goal is ``UNKNOWN``, and if some are answered the goal is
      ``PARTIAL``;
    * any observed condition that does not hold makes the goal ``VIOLATED`` — one
      broken guarantee is enough, and the others holding does not redeem it;
    * only when every condition has an observation and all hold is the goal ``MET``.
    """
    if goal is None:
        return GoalVerdict(GoalOutcome.UNKNOWN, reason="no goal is bound to this session")
    conditions = list(goal.success)
    if not conditions:
        return GoalVerdict(
            GoalOutcome.UNKNOWN,
            reason="the goal states no success condition, so nothing could confirm it",
        )

    by_kind: dict[str, list[ConditionObservation]] = {}
    for observation in observations:
        by_kind.setdefault(observation.kind, []).append(observation)

    checked: list[dict[str, Any]] = []
    answered = 0
    for condition in conditions:
        kind = str(condition.get("kind") or "")
        seen = by_kind.get(kind, [])
        if not seen:
            checked.append({
                "kind": kind,
                "description": condition.get("description", ""),
                "answered": False,
                "holds": None,
                "reason": "no observation of this condition was supplied",
            })
            continue
        answered += 1
        holds = all(item.holds for item in seen)
        checked.append({
            "kind": kind,
            "description": condition.get("description", ""),
            "answered": True,
            "holds": holds,
            "sources": [item.source for item in seen if item.source],
            "detail": "; ".join(item.detail for item in seen if item.detail),
        })

    if any(item["answered"] and item["holds"] is False for item in checked):
        return GoalVerdict(
            GoalOutcome.VIOLATED,
            checked=tuple(checked),
            reason="an observed condition does not hold",
        )
    if answered == 0:
        return GoalVerdict(
            GoalOutcome.UNKNOWN,
            checked=tuple(checked),
            reason="no condition has been observed",
        )
    if answered < len(conditions):
        return GoalVerdict(
            GoalOutcome.PARTIAL,
            checked=tuple(checked),
            reason=f"{answered} of {len(conditions)} condition(s) observed",
        )
    return GoalVerdict(
        GoalOutcome.MET,
        checked=tuple(checked),
        reason="every condition was observed and holds",
    )


__all__ = [
    "ConditionObservation",
    "GoalOutcome",
    "GoalVerdict",
    "evaluate",
]
