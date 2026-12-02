"""Continuum X missions — an objective with a lifecycle, not a scheduled command.

:mod:`actionmesh.voiceos.continuum` owns the older single GoalContract loop, which
this module deliberately does not replace: that monitors one contract with a fixed
interval, and this models a mission with an owner, a recovery budget and a verdict
separate from its state. The existing loop keeps working unchanged.

Three distinctions carry almost all of the correctness here, and each exists because
collapsing it produces a specific wrong behaviour:

* **Lifecycle is not verdict.** A mission can be ``ACTIVE`` while its goal is
  ``VIOLATED`` (observed broken, recovery not started) or ``WAITING_APPROVAL`` while the
  verdict is ``VIOLATED`` (a repair is proposed). A single "status" field would force
  one of those into the other and lose the question a user actually asks: is the thing
  broken, or is the machinery stuck?
* **An observation failure is not a goal violation.** A check that could not run — the
  device is offline, the capability is forbidden — tells you nothing about whether the
  service is healthy. Reporting it as ``VIOLATED`` would trigger repairs for a goal
  that may be perfectly fine.
* **A completed command is not a met goal.** The verdict comes from observing the
  goal's own condition, never from an execution reporting success.

Ownership is the fourth: exactly one worker may drive a mission's lifecycle at a time,
held by a lease that can expire. A lease rather than a flag because a flag cannot
express "the holder died" — and an abandoned mission must be recoverable without two
processes both believing they own it.
"""

from __future__ import annotations

import time
import uuid
from dataclasses import dataclass, field
from enum import StrEnum
from typing import Any


class Lifecycle(StrEnum):
    """Where the machinery is. Says nothing about whether the goal holds."""

    DRAFT = "draft"
    READY = "ready"
    ACTIVE = "active"
    OBSERVING = "observing"
    WAITING_APPROVAL = "waiting_approval"
    RECOVERING = "recovering"
    VERIFYING = "verifying"
    PAUSED = "paused"
    BLOCKED = "blocked"
    ESCALATED = "escalated"
    COMPLETED = "completed"
    CANCELLED = "cancelled"
    EXPIRED = "expired"
    INTERRUPTED = "interrupted"

    @property
    def terminal(self) -> bool:
        return self in {
            Lifecycle.COMPLETED, Lifecycle.CANCELLED, Lifecycle.EXPIRED,
        }

    @property
    def may_dispatch(self) -> bool:
        """Whether a mission in this state may start new work.

        ``PAUSED`` and ``BLOCKED`` are not terminal — a paused mission can resume —
        but neither may dispatch, which is the property a scheduler actually checks.
        """
        return self in {
            Lifecycle.ACTIVE, Lifecycle.OBSERVING, Lifecycle.RECOVERING,
            Lifecycle.VERIFYING, Lifecycle.WAITING_APPROVAL,
        }


class Verdict(StrEnum):
    """Whether the goal holds, as an observation found it. Not the mission's state."""

    MET = "met"
    VIOLATED = "violated"
    UNKNOWN = "unknown"
    CONFLICTING = "conflicting"
    PARTIAL = "partial"


class RecoveryPolicy(StrEnum):
    """How far a mission may go on its own, decided before it starts.

    There is deliberately no "fix anything" policy. The strongest is a preauthorised
    bounded repair, which still names the resources, capabilities and attempt ceiling it
    was granted for — so "autonomous" never means "unbounded".
    """

    OBSERVE_ONLY = "observe_only"
    NOTIFY_ONLY = "notify_only"
    PROPOSE_REPAIR = "propose_repair"
    APPROVAL_REQUIRED = "approval_required"
    PREAUTHORIZED_BOUNDED_REPAIR = "preauthorized_bounded_repair"

    @property
    def may_repair(self) -> bool:
        return self in {
            RecoveryPolicy.APPROVAL_REQUIRED,
            RecoveryPolicy.PREAUTHORIZED_BOUNDED_REPAIR,
        }

    @property
    def needs_approval(self) -> bool:
        """Whether a repair must wait for a person, whatever it was preauthorised for.

        A preauthorised repair does not need approval *for each attempt* — that is what
        preauthorisation means — but it still needs the grant to exist and still be in
        scope. This property is about the per-attempt gate only.
        """
        return self is RecoveryPolicy.APPROVAL_REQUIRED


class Trigger(StrEnum):
    """Why an observation happened."""

    IMMEDIATE = "immediate"
    SCHEDULED = "scheduled"
    EVENT = "event"
    RESUME = "resume"
    RECOVERY = "recovery"


@dataclass
class Lease:
    """The right to drive one mission's lifecycle, for a while.

    ``holder`` identifies the worker and ``expires_at`` is a monotonic deadline. A
    second worker may take over only after expiry, and taking over *fences* the first:
    the old holder's writes must be rejected, which is why the epoch is checked on
    every state transition rather than only when the lease is acquired.
    """

    holder: str
    expires_at: float
    epoch: int = 0

    def live(self, now: float) -> bool:
        return now < self.expires_at

    def as_dict(self) -> dict[str, Any]:
        return {"holder": self.holder, "expires_at": self.expires_at, "epoch": self.epoch}


class Ownership:
    """Lease ownership for a set of missions, with fencing.

    Kept separate from the mission record so the same logic can guard any durable
    object, and so a test can drive a clock by hand instead of sleeping.
    """

    def __init__(self, *, lease_seconds: float = 30.0) -> None:
        self._leases: dict[str, Lease] = {}
        self._lease_seconds = lease_seconds

    def acquire(self, mission_id: str, holder: str, *, now: float | None = None) -> Lease | None:
        """Take the lease when it is free or expired; ``None`` when someone else holds it.

        A live lease is never stolen. Returning ``None`` rather than blocking is
        deliberate: a caller that cannot own the mission must not proceed to observe or
        repair it, and waiting would make a scheduler's timing depend on another
        worker's health.
        """
        moment = now if now is not None else time.monotonic()
        current = self._leases.get(mission_id)
        if current is not None and current.live(moment) and current.holder != holder:
            return None
        epoch = (current.epoch + 1) if current is not None else 1
        lease = Lease(holder=holder, expires_at=moment + self._lease_seconds, epoch=epoch)
        self._leases[mission_id] = lease
        return lease

    def renew(self, mission_id: str, holder: str, *, now: float | None = None) -> Lease | None:
        moment = now if now is not None else time.monotonic()
        current = self._leases.get(mission_id)
        if current is None or current.holder != holder or not current.live(moment):
            return None
        renewed = Lease(holder=holder, expires_at=moment + self._lease_seconds, epoch=current.epoch)
        self._leases[mission_id] = renewed
        return renewed

    def holds(self, mission_id: str, holder: str, epoch: int, *, now: float | None = None) -> bool:
        """Whether ``holder`` may still write, checked on every transition.

        The epoch is what makes takeover safe: after another worker takes an expired
        lease, the first holder's epoch is stale and every write it attempts is refused,
        even though its own clock may say the lease is still good.
        """
        moment = now if now is not None else time.monotonic()
        current = self._leases.get(mission_id)
        return (
            current is not None
            and current.holder == holder
            and current.epoch == epoch
            and current.live(moment)
        )

    def release(self, mission_id: str, holder: str) -> bool:
        current = self._leases.get(mission_id)
        if current is None or current.holder != holder:
            return False
        del self._leases[mission_id]
        return True

    def abandoned(self, *, now: float | None = None) -> tuple[str, ...]:
        """Missions whose lease has expired, for a reconciler to pick up."""
        moment = now if now is not None else time.monotonic()
        return tuple(
            mission_id for mission_id, lease in self._leases.items() if not lease.live(moment)
        )


@dataclass
class Mission:
    """One persistent objective and everything needed to keep working on it.

    ``verdict`` is the last thing an observation concluded; ``verdict_at`` is when. A
    stale verdict is not a current one, which is why the timestamp travels with it — a
    reader that showed "met" from an hour ago would be reporting the past as the present.
    """

    mission_id: str
    objective: str
    actor_id: str = ""
    project_id: str = ""
    device_id: str = ""
    resources: tuple[str, ...] = ()
    success_conditions: tuple[dict[str, Any], ...] = ()
    recovery: RecoveryPolicy = RecoveryPolicy.OBSERVE_ONLY
    state: Lifecycle = Lifecycle.DRAFT
    verdict: Verdict = Verdict.UNKNOWN
    verdict_at: float | None = None
    #: How many repairs this mission may attempt, and how many it has. The ceiling is
    #: part of the mission so a restart cannot reset it.
    max_repairs: int = 2
    repairs: int = 0
    #: Per-mission recovery cooldown, in seconds. A repair may not be *dispatched*
    #: again until this long after the previous dispatch. Zero (the default) means no
    #: cooldown. It is a contract field like max_repairs, stored in the mission so a
    #: restart cannot forget it, and it never authorizes anything on its own — it can
    #: only delay, never permit, a repair the policy and budget must still allow.
    cooldown_s: float = 0.0
    #: When the last repair was *dispatched* (``begin_repair``). The cooldown is measured
    #: from here, a durable wall-clock instant, not an in-memory timer.
    last_repair_at: float | None = None
    #: Whether the goal must be independently verified before a repair counts. Kept
    #: explicit because "the command worked" is the failure this whole system prevents.
    requires_verification: bool = True
    expires_at: float | None = None
    #: Why the mission is blocked or escalated, in words a person reads. Empty when
    #: there is nothing to explain.
    reason: str = ""
    #: Evidence the mission cites, by identifier only.
    evidence: tuple[str, ...] = ()
    created_at: float = field(default_factory=time.time)
    updated_at: float = field(default_factory=time.time)

    @property
    def repairs_remaining(self) -> int:
        return max(0, self.max_repairs - self.repairs)

    def cooldown_remaining(self, *, now: float | None = None) -> float:
        """Seconds left before a repair may dispatch again, or 0 when it may.

        Measured from the durable ``last_repair_at`` wall-clock instant against the
        caller's clock, so a restart or a long gap is respected without any in-memory
        timer. A mission that has never repaired, or has no cooldown, is always ready.
        """
        if self.cooldown_s <= 0 or self.last_repair_at is None:
            return 0.0
        moment = now if now is not None else time.time()
        return max(0.0, (self.last_repair_at + self.cooldown_s) - moment)

    def as_dict(self) -> dict[str, Any]:
        return {
            "mission_id": self.mission_id,
            "objective": self.objective,
            "actor_id": self.actor_id,
            "project_id": self.project_id,
            "device_id": self.device_id,
            "resources": list(self.resources),
            "success_conditions": [dict(item) for item in self.success_conditions],
            "recovery": self.recovery.value,
            "state": self.state.value,
            "verdict": self.verdict.value,
            "verdict_at": self.verdict_at,
            "max_repairs": self.max_repairs,
            "repairs": self.repairs,
            "repairs_remaining": self.repairs_remaining,
            "cooldown_s": self.cooldown_s,
            "last_repair_at": self.last_repair_at,
            "requires_verification": self.requires_verification,
            "expires_at": self.expires_at,
            "reason": self.reason,
            "evidence": list(self.evidence),
            "created_at": self.created_at,
            "updated_at": self.updated_at,
        }

    @staticmethod
    def from_dict(raw: dict[str, Any]) -> Mission:
        def pick(enum_cls: Any, value: Any, default: Any) -> Any:
            try:
                return enum_cls(str(value or default.value))
            except ValueError:
                return default

        return Mission(
            mission_id=str(raw.get("mission_id") or f"mission_{uuid.uuid4().hex[:10]}"),
            objective=str(raw.get("objective") or ""),
            actor_id=str(raw.get("actor_id") or ""),
            project_id=str(raw.get("project_id") or ""),
            device_id=str(raw.get("device_id") or ""),
            resources=tuple(str(item) for item in raw.get("resources") or []),
            success_conditions=tuple(
                dict(item) for item in raw.get("success_conditions") or []
                if isinstance(item, dict)
            ),
            recovery=pick(RecoveryPolicy, raw.get("recovery"), RecoveryPolicy.OBSERVE_ONLY),
            state=pick(Lifecycle, raw.get("state"), Lifecycle.DRAFT),
            verdict=pick(Verdict, raw.get("verdict"), Verdict.UNKNOWN),
            verdict_at=raw.get("verdict_at") if isinstance(raw.get("verdict_at"), (int, float)) else None,
            max_repairs=int(raw.get("max_repairs") or 0),
            repairs=int(raw.get("repairs") or 0),
            cooldown_s=float(raw.get("cooldown_s") or 0.0),
            last_repair_at=(
                raw.get("last_repair_at")
                if isinstance(raw.get("last_repair_at"), (int, float)) else None
            ),
            requires_verification=raw.get("requires_verification") is not False,
            expires_at=raw.get("expires_at") if isinstance(raw.get("expires_at"), (int, float)) else None,
            reason=str(raw.get("reason") or ""),
            evidence=tuple(str(item) for item in raw.get("evidence") or []),
            created_at=float(raw.get("created_at") or time.time()),
            updated_at=float(raw.get("updated_at") or time.time()),
        )


class TransitionError(ValueError):
    """A transition the mission's current state does not allow."""


#: Which lifecycle states may follow which. Written as data so a reader can check the
#: machine without tracing branches, and so an impossible transition fails loudly
#: instead of leaving a mission in a state nobody designed.
_ALLOWED: dict[Lifecycle, frozenset[Lifecycle]] = {
    Lifecycle.DRAFT: frozenset({Lifecycle.READY, Lifecycle.CANCELLED}),
    Lifecycle.READY: frozenset({Lifecycle.ACTIVE, Lifecycle.CANCELLED, Lifecycle.EXPIRED}),
    Lifecycle.ACTIVE: frozenset({Lifecycle.OBSERVING, Lifecycle.PAUSED, Lifecycle.BLOCKED,
                                 Lifecycle.CANCELLED, Lifecycle.EXPIRED, Lifecycle.INTERRUPTED,
                                 Lifecycle.COMPLETED, Lifecycle.ESCALATED}),
    Lifecycle.OBSERVING: frozenset({Lifecycle.ACTIVE, Lifecycle.WAITING_APPROVAL,
                                    Lifecycle.RECOVERING, Lifecycle.BLOCKED, Lifecycle.PAUSED,
                                    Lifecycle.ESCALATED, Lifecycle.CANCELLED, Lifecycle.EXPIRED,
                                    Lifecycle.INTERRUPTED, Lifecycle.COMPLETED}),
    Lifecycle.WAITING_APPROVAL: frozenset({Lifecycle.RECOVERING, Lifecycle.OBSERVING,
                                           Lifecycle.ACTIVE, Lifecycle.ESCALATED,
                                           Lifecycle.CANCELLED, Lifecycle.PAUSED,
                                           Lifecycle.EXPIRED, Lifecycle.INTERRUPTED}),
    Lifecycle.RECOVERING: frozenset({Lifecycle.VERIFYING, Lifecycle.ESCALATED,
                                     Lifecycle.BLOCKED, Lifecycle.OBSERVING,
                                     Lifecycle.INTERRUPTED, Lifecycle.CANCELLED,
                                     Lifecycle.PAUSED}),
    Lifecycle.VERIFYING: frozenset({Lifecycle.ACTIVE, Lifecycle.OBSERVING, Lifecycle.ESCALATED,
                                    Lifecycle.BLOCKED, Lifecycle.INTERRUPTED, Lifecycle.CANCELLED,
                                    Lifecycle.PAUSED}),
    Lifecycle.PAUSED: frozenset({Lifecycle.ACTIVE, Lifecycle.OBSERVING, Lifecycle.CANCELLED,
                                 Lifecycle.EXPIRED}),
    Lifecycle.BLOCKED: frozenset({Lifecycle.ACTIVE, Lifecycle.OBSERVING, Lifecycle.ESCALATED,
                                  Lifecycle.CANCELLED, Lifecycle.EXPIRED, Lifecycle.PAUSED}),
    Lifecycle.ESCALATED: frozenset({Lifecycle.ACTIVE, Lifecycle.CANCELLED, Lifecycle.COMPLETED,
                                    Lifecycle.EXPIRED, Lifecycle.PAUSED}),
    Lifecycle.INTERRUPTED: frozenset({Lifecycle.OBSERVING, Lifecycle.ACTIVE, Lifecycle.CANCELLED,
                                      Lifecycle.EXPIRED, Lifecycle.ESCALATED}),
    Lifecycle.COMPLETED: frozenset(),
    Lifecycle.CANCELLED: frozenset(),
    Lifecycle.EXPIRED: frozenset(),
}


def transition(mission: Mission, to: Lifecycle, *, reason: str = "", now: float | None = None) -> Mission:
    """Move a mission to ``to``, refusing a move the machine does not allow.

    Refusing is the point: a scheduler that could move a cancelled mission back to
    ``ACTIVE`` would revive work the user stopped. Terminal states have no outgoing
    edges at all.
    """
    moment = now if now is not None else time.time()
    if to is mission.state:
        return mission
    allowed = _ALLOWED.get(mission.state, frozenset())
    if to not in allowed:
        raise TransitionError(
            f"a mission in {mission.state.value!r} cannot become {to.value!r}"
        )
    if mission.expires_at is not None and moment >= mission.expires_at and to is not Lifecycle.EXPIRED:
        raise TransitionError("the mission has expired")
    mission.state = to
    mission.updated_at = moment
    if reason:
        mission.reason = reason
    return mission


def record_observation(
    mission: Mission, verdict: Verdict, *, evidence: tuple[str, ...] = (), now: float | None = None
) -> Mission:
    """Store what an observation concluded, and when.

    A verdict of ``UNKNOWN`` is stored as such rather than ignored: "we looked and could
    not tell" is different from "we have not looked", and the timestamp is what
    distinguishes them. Only ``VIOLATED`` starts recovery; the caller decides that, not
    this function.
    """
    moment = now if now is not None else time.time()
    mission.verdict = verdict
    mission.verdict_at = moment
    mission.updated_at = moment
    if evidence:
        mission.evidence = tuple(dict.fromkeys((*mission.evidence, *evidence)))
    return mission


def begin_repair(mission: Mission, *, now: float | None = None) -> Mission:
    """Spend one repair attempt, or refuse because the mission has none left.

    Called *before* the repair is dispatched, so an attempt that is interrupted still
    counts. Counting only completed attempts would let a crash loop retry forever.
    """
    moment = now if now is not None else time.time()
    if mission.repairs >= mission.max_repairs:
        raise TransitionError(
            f"the repair budget is spent ({mission.max_repairs}); escalate instead of repairing"
        )
    if not mission.recovery.may_repair:
        raise TransitionError(
            f"recovery policy {mission.recovery.value!r} does not permit repair"
        )
    mission.repairs += 1
    # The cooldown starts when the repair is *dispatched*, the same moment the budget is
    # spent. Both are durable so a restart cannot forget either.
    mission.last_repair_at = moment
    mission.updated_at = moment
    return mission


__all__ = [
    "Lease",
    "Lifecycle",
    "Mission",
    "Ownership",
    "RecoveryPolicy",
    "TransitionError",
    "Trigger",
    "Verdict",
    "begin_repair",
    "record_observation",
    "transition",
]
