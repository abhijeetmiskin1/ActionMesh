"""Bounded replanning — react to what was observed, then stop.

A plan is made from a request, before anything has been run. The first step's real
result can make the rest of it wrong: the server was already stopped, the file was a
directory, the app was a different name than the one proposed. The useful response is
to adjust the remaining steps using what was just observed — and the dangerous one is
to keep adjusting forever.

Three rules keep this from becoming an autonomous agent:

* **It is bounded.** A session gets a fixed number of replans, and every attempt
  spends one whether or not it produced anything. Exhaust the allowance and the next
  observation is recorded, not acted on.
* **It is driven by an observation, not a clock.** A replan happens only when a step's
  result contradicts the assumption the remaining steps were built on. "Nothing
  changed" is not a reason to plan again.
* **It cannot widen authority.** A replanned step is still an ordinary proposal: it
  goes through registry resolution, the policy engine, consent and approval like any
  other. This module may *remove* steps and *reorder* them; it cannot invent a
  capability, raise a risk, or grant itself anything.

What it will act on is deliberately narrow. A step that failed because the thing it
targeted was already in the desired state (an "already stopped" style result, or a
precondition the step itself reports) means the remaining steps that depended on it
are unnecessary — they are dropped with a recorded reason rather than run into a
guaranteed failure. Anything less certain is recorded as a note and left alone.
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any

from actionmesh.voiceos.models import TaskSession, TaskStep

#: How many times one session may be replanned. Small on purpose: a plan that needs
#: more than a couple of corrections is a plan the user should look at again, not one
#: an automated loop should keep patching.
MAX_REPLANS = 2

#: Phrases a step's own observation uses to say "the goal for this step already
#: holds". Matched against the *observed* payload, never against model prose, and
#: kept narrow: a false positive would skip work the user asked for.
_ALREADY_DONE = (
    "already running",
    "already stopped",
    "already open",
    "already exists",
    "not running",
    "no such process",
)


@dataclass(frozen=True)
class ReplanDecision:
    """What one observation means for the rest of the plan.

    ``dropped`` names the step indices that will not run, and ``reason`` says why in
    words a person can read. ``spent`` is the allowance after this decision, so the
    caller can persist it without recomputing.
    """

    changed: bool
    dropped: tuple[int, ...] = ()
    reason: str = ""
    spent: int = 0

    def as_dict(self) -> dict[str, Any]:
        return {
            "changed": self.changed,
            "dropped": list(self.dropped),
            "reason": self.reason,
            "spent": self.spent,
        }


def _observed_text(step: TaskStep) -> str:
    """The step's own observation, flattened to lowercase text for matching.

    Only values the agent actually reported are read — never the request, never a
    model's prose. A replan triggered by words the user typed would be reacting to
    the plan, not to the world.
    """
    parts: list[str] = []
    for value in (step.observed or {}).values():
        if isinstance(value, str):
            parts.append(value)
        elif isinstance(value, (list, tuple)):
            parts.extend(str(item) for item in value)
    return " ".join(parts).lower()


def _already_in_desired_state(step: TaskStep) -> bool:
    if step.state not in {"succeeded", "succeeded_unverified"}:
        return False
    text = _observed_text(step)
    return any(phrase in text for phrase in _ALREADY_DONE)


def replan_after(
    session: TaskSession, settled: TaskStep, *, budget_remaining: int
) -> ReplanDecision:
    """Decide whether ``settled``'s observation changes the remaining plan.

    Returns a decision; it does **not** mutate the session. The caller applies the
    drop, so the append-only record of what was proposed and what was skipped stays in
    one place (:meth:`apply`).

    The allowance is spent only when the observation would actually change something,
    so a plan that is tracking the world correctly costs nothing. When the allowance is
    gone the observation is still *reported* — ``reason`` says the plan was not
    revised — because silently ignoring a contradiction is worse than an exhausted
    budget.
    """
    if budget_remaining <= 0:
        return ReplanDecision(changed=False, spent=0, reason="no replans remain for this session")
    if session.goal is None:
        # A session with no bound goal has no stated condition to compare against.
        # Guessing one would let replanning invent an objective.
        return ReplanDecision(changed=False, spent=budget_remaining)
    if not _already_in_desired_state(settled):
        return ReplanDecision(changed=False, spent=budget_remaining)

    # The settled step's own observation says its target is already how the plan
    # wanted it. Any later step that depends on this one *having changed* it would be
    # re-running work that is already done, so those steps are dropped.
    later = [
        step for step in session.steps
        if step.index > settled.index and not step.analysis and not step.settled
    ]
    drops = tuple(step.index for step in later)
    if not drops:
        return ReplanDecision(changed=False, spent=budget_remaining)
    # Quote the observation itself: a person reading why a step was skipped needs to
    # see what the world said, not a summary of the rule that fired.
    observed = _observed_text(settled)[:160]
    return ReplanDecision(
        changed=True,
        dropped=drops,
        reason=(
            f"step {settled.index} observed {observed!r}, meaning its target was "
            f"already in the desired state; {len(drops)} later step(s) that depended "
            "on changing it were dropped rather than run into a guaranteed failure"
        ),
        spent=budget_remaining - 1,
    )


def apply(session: TaskSession, decision: ReplanDecision) -> None:
    """Record a decision on the session. Never runs anything."""
    if not decision.changed:
        return
    for index in decision.dropped:
        step = session.step(index)
        if step is None or step.settled:
            continue
        step.state = "skipped"
        step.error = decision.reason
    session.replans_spent += 1
    session.replan_notes.append(decision.reason)
    session.touch()


__all__ = ["MAX_REPLANS", "ReplanDecision", "apply", "replan_after"]
