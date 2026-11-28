"""The coordinator — the loop that turns a stored mission into observed, verified work.

Everything before this was the ability to describe an autonomous mission. This is the
thing that runs one: it picks due missions, takes a lease, observes, decides, and
either schedules the next look or stops with a reason.

Three properties are structural:

* **Observation is injected, not implemented here.** The coordinator is handed the
  functions that read the world, so it cannot invent an observation it was not given,
  and a deployment wires the capabilities it actually registers. A missing observer
  produces ``UNKNOWN`` — never ``MET``, and never an exception that takes down the
  other missions.
* **One mission's failure does not stop the others.** A cycle catches per mission and
  records why that one failed. A coordinator that died on the first bad mission would
  leave the rest unobserved with no sign anything was wrong.
* **It does not repair unless the mission says it may.** Observation and recovery are
  separate decisions, and the policy on the mission decides the second. Seeing a
  violation is never itself permission to fix it.

The coordinator holds no state between cycles. Everything it needs is in the store, so
a restart resumes where the last cycle left off rather than from what this process
happened to be holding.
"""

from __future__ import annotations

import contextlib
import time
import uuid
from collections.abc import Callable
from dataclasses import dataclass, field
from typing import Any

from actionmesh.voiceos.continuum_mission import (
    Lifecycle,
    Mission,
    RecoveryPolicy,
    TransitionError,
    Verdict,
    record_observation,
    transition,
)

#: How long a lease lasts before another worker may take the mission over. Short enough
#: that a dead worker is replaced quickly, long enough that a slow observation does not
#: lose its own lease mid-cycle.
LEASE_SECONDS = 60.0

#: The default gap between observations, when a mission does not name one. Not a
#: scheduler tick — a mission's own interval.
DEFAULT_INTERVAL_S = 30.0


@dataclass(frozen=True)
class ObservationResult:
    """What one observation found. Produced by an injected observer, never synthesised."""

    verdict: Verdict
    #: Evidence references the verdict rests on. Identifiers, not content.
    evidence: tuple[str, ...] = ()
    #: Why it is unknown, when it is. A reader needs to tell "looked, could not tell"
    #: from "did not look".
    reason: str = ""
    #: A fault the observer attributed, when it could. Passed to diagnosis so a
    #: hypothesis is grounded in what was actually seen.
    fault: str = ""

    def as_dict(self) -> dict[str, Any]:
        return {"verdict": self.verdict.value, "evidence": list(self.evidence),
                "reason": self.reason, "fault": self.fault}


#: ``observer(mission)`` returning an :class:`ObservationResult`, or a coroutine
#: yielding one. Both are accepted because the production observer executes a
#: capability (asynchronous) while a test's is usually a plain function; the
#: coordinator bridges them in :func:`_resolve_observation`.
#:
#: Raises nothing the coordinator must know about: an exception is caught and reported
#: as an unknown observation with the error.
Observer = Callable[[Mission], Any]


@dataclass
class CycleResult:
    """What one scheduling cycle did, for a caller that wants to report it."""

    observed: list[str] = field(default_factory=list)
    skipped: list[str] = field(default_factory=list)
    failed: list[tuple[str, str]] = field(default_factory=list)
    #: Missions that transitioned, and to what. Enough for a UI to show movement
    #: without re-reading everything.
    transitions: list[tuple[str, str]] = field(default_factory=list)

    def as_dict(self) -> dict[str, Any]:
        return {
            "observed": list(self.observed),
            "skipped": list(self.skipped),
            "failed": [{"mission": m, "error": e} for m, e in self.failed],
            "transitions": [{"mission": m, "to": s} for m, s in self.transitions],
        }


def _resolve_observation(observer: Observer, mission: Mission) -> ObservationResult:
    """Run an observer, awaiting it when it is a coroutine function.

    The production observer executes a capability, which is inherently asynchronous —
    it awaits the executor. The coordinator's contract is synchronous because a cycle
    runs in a worker thread, so the two are bridged here rather than making every
    caller care which kind of observer it was given.

    ``asyncio.run`` is correct here: a cycle is already off the event loop (the
    scheduler runs it in a thread), so there is no running loop to nest inside.
    """
    result = observer(mission)
    if hasattr(result, "__await__"):
        import asyncio

        result = asyncio.run(result)  # type: ignore[arg-type]
    return result


class Coordinator:
    """One scheduling loop over the mission store.

    ``holder`` identifies this worker. Two coordinators may run against the same store;
    the lease decides which one drives a given mission, and the loser skips it rather
    than duplicating the observation.
    """

    def __init__(
        self,
        store: Any,
        *,
        observer: Observer,
        holder: str = "",
        lease_seconds: float = LEASE_SECONDS,
        clock: Callable[[], float] | None = None,
        interval_s: float = DEFAULT_INTERVAL_S,
        recovery: Any = None,
        known: Any = None,
        resolve_target: Any = None,
        checks: Any = None,
    ) -> None:
        self.store = store
        self.observer = observer
        self.holder = holder or f"coordinator-{uuid.uuid4().hex[:8]}"
        self.lease_seconds = lease_seconds
        self.clock = clock or time.time
        self.interval_s = interval_s
        #: The recovery runner, when this deployment can repair. Absent means a
        #: violation is observed and escalated according to policy but never acted on,
        #: which is the correct behaviour for a deployment with no repair adapters.
        self.recovery = recovery
        #: What this deployment registers, and how to turn a mission's resource into
        #: capability arguments. Both are needed only when proposing a repair.
        self.known = known if callable(known) else (lambda _name: False)
        self.resolve_target = resolve_target
        #: The registry's schema validator, so a proposal is checked against the same
        #: schema the executor will enforce.
        self.checks = checks

    # -- one cycle ---------------------------------------------------------
    def cycle(self, *, limit: int = 25) -> CycleResult:
        """Observe every due mission this worker may drive.

        Returns what it did. Never raises for a per-mission problem: a mission whose
        observation failed is recorded in ``failed`` and the cycle continues, because
        the other missions are somebody's actual objective.
        """
        result = CycleResult()
        now = self.clock()
        for mission, _due in self.store.due_missions(now=now, limit=limit):
            if mission.state.terminal:
                result.skipped.append(mission.mission_id)
                continue
            epoch = self.store.claim(mission.mission_id, self.holder, now=now,
                                     lease_s=self.lease_seconds)
            if epoch is None:
                # Another worker owns it. Skipping is the whole point of the lease.
                result.skipped.append(mission.mission_id)
                continue
            try:
                self._observe_one(mission, epoch, result)
            except Exception as exc:  # one bad mission must not stop the others
                result.failed.append((mission.mission_id, f"{type(exc).__name__}: {exc}"))
                self._pause(mission, f"observation failed: {type(exc).__name__}", now)
            finally:
                self.store.release(mission.mission_id, self.holder)
        return result

    # -- one mission -------------------------------------------------------
    def _observe_one(self, mission: Mission, epoch: int, result: CycleResult) -> None:
        now = self.clock()
        # The lease is checked again here, because a cycle may be long and another
        # worker may have taken over between the claim and this moment.
        if not self.store.holds(mission.mission_id, self.holder, epoch, now=now):
            result.skipped.append(mission.mission_id)
            return
        if mission.expires_at is not None and now >= mission.expires_at:
            transition(mission, Lifecycle.EXPIRED, reason="the mission's expiry passed", now=now)
            self.store.save_mission(mission)
            result.transitions.append((mission.mission_id, mission.state.value))
            return
        if not mission.state.may_dispatch:
            result.skipped.append(mission.mission_id)
            return

        try:
            transition(mission, Lifecycle.OBSERVING, now=now)
        except TransitionError:
            result.skipped.append(mission.mission_id)
            return

        try:
            observation = _resolve_observation(self.observer, mission)
        except Exception as exc:
            # An observer that raised tells us nothing about the resource. Reporting it
            # as a violation would start repairs for a goal that may be fine.
            observation = ObservationResult(
                verdict=Verdict.UNKNOWN,
                reason=f"the observer failed: {type(exc).__name__}",
            )

        record_observation(mission, observation.verdict, evidence=observation.evidence, now=now)
        result.observed.append(mission.mission_id)
        if observation.reason:
            mission.reason = observation.reason

        next_at = now + self.interval_s
        if observation.verdict is Verdict.MET:
            self._settle(mission, Lifecycle.ACTIVE, next_at, result)
        elif observation.verdict is Verdict.VIOLATED:
            self._on_violation(mission, next_at, result)
        else:
            # UNKNOWN, CONFLICTING and PARTIAL are not failures of the resource. They
            # say the evidence does not settle it, so the mission keeps looking rather
            # than repairing something nobody established is broken.
            self._settle(mission, Lifecycle.ACTIVE, next_at, result)

    def _on_violation(self, mission: Mission, next_at: float, result: CycleResult) -> None:
        """A violation is observed. Whether it is repaired is the policy's decision.

        Three outcomes, and the first two are the common case: a policy that does not
        permit repair keeps observing, and an exhausted budget escalates. Only
        ``APPROVAL_REQUIRED`` stops dispatching to wait for a person.

        This was previously written as three separate branches for OBSERVE_ONLY,
        NOTIFY_ONLY and ``not may_repair``, all of which settled to ACTIVE — the same
        thing the final branch did. Removing them changed nothing observable, which is
        how the redundancy was found; one check says the same thing once.
        """
        if not mission.recovery.may_repair:
            # Notification and proposal are the caller's business; this loop's job is
            # to keep the observation going and leave the decision to them.
            self._settle(mission, Lifecycle.ACTIVE, next_at, result)
            return
        if mission.repairs_remaining <= 0:
            self._escalate(mission, "the repair budget is spent", next_at, result)
            return
        # A repairable deployment proposes an eligible action through the recovery
        # runner, which asks policy, re-observes, reserves and dispatches through the
        # existing executor. Without a runner (a deployment with no repair adapters)
        # there is nothing to dispatch, so the mission keeps observing rather than
        # pretending a repair is pending.
        if self.recovery is not None:
            self._attempt_recovery(mission, next_at, result)
            return
        if mission.recovery is RecoveryPolicy.APPROVAL_REQUIRED:
            self._wait_for_approval(mission, next_at, result)
            return
        self._settle(mission, Lifecycle.ACTIVE, next_at, result)

    def _attempt_recovery(self, mission: Mission, next_at: float,
                          result: CycleResult) -> None:
        """Propose and, when policy permits, dispatch one bounded repair.

        The proposal comes from the recovery module's capability table, so a repair is
        only ever something this deployment registers. The runner does the ordering —
        policy, fresh observation, atomic reservation, dispatch, fresh verification —
        and this method only records what it concluded.

        An attempt that does not recover leaves the mission active with an accurate
        reason. It does not retry: the next cycle observes again, and a further repair
        waits for the mission's own policy and budget.
        """
        from actionmesh.voiceos.recovery import propose

        fault = str(getattr(self, "_last_fault", "") or "")
        proposal = propose(
            mission,
            fault=fault,
            evidence=mission.evidence[-3:],
            known=self._known_capability(),
            resolve_target=self._resolve_target(),
            checks=getattr(self, "checks", None),
        )
        if proposal is None:
            self._escalate(
                mission,
                "no registered capability can repair this condition, so it was not attempted",
                next_at,
                result,
            )
            return
        attempt = self.recovery.attempt_now(mission, proposal)
        mission.reason = attempt.detail or mission.reason
        if attempt.state.value == "interrupted":
            # The dispatch may have happened. Leaving the mission active would let the
            # next cycle repair again over an effect nobody established.
            self._escalate(mission, f"a repair was interrupted: {attempt.detail}",
                           next_at, result)
            return
        self._settle(mission, Lifecycle.ACTIVE, next_at, result)

    def _known_capability(self) -> Any:
        """Whether a capability is registered, as the recovery module asks it."""
        return self.known

    def _resolve_target(self) -> Any:
        return self.resolve_target

    def _settle(self, mission: Mission, to: Lifecycle, next_at: float,
                result: CycleResult) -> None:
        try:
            transition(mission, to, now=self.clock())
        except TransitionError:
            mission.state = to
            mission.updated_at = self.clock()
        self.store.save_mission(mission, next_observation_at=next_at)
        result.transitions.append((mission.mission_id, mission.state.value))

    def _wait_for_approval(self, mission: Mission, next_at: float,
                           result: CycleResult) -> None:
        try:
            transition(mission, Lifecycle.WAITING_APPROVAL,
                       reason="a repair needs approval before it can run", now=self.clock())
        except TransitionError:
            return
        self.store.save_mission(mission, next_observation_at=next_at)
        result.transitions.append((mission.mission_id, mission.state.value))

    def _escalate(self, mission: Mission, reason: str, next_at: float,
                  result: CycleResult) -> None:
        try:
            transition(mission, Lifecycle.ESCALATED, reason=reason, now=self.clock())
        except TransitionError:
            return
        # An escalated mission keeps its schedule: the escalation is for a person to
        # read, and the mission may still recover on its own if the resource does.
        self.store.save_mission(mission, next_observation_at=next_at)
        result.transitions.append((mission.mission_id, mission.state.value))

    def _pause(self, mission: Mission, reason: str, now: float) -> None:
        """Stop dispatching for this mission without claiming anything about the goal.

        Used when the coordinator itself failed, which says nothing about the resource.
        A paused mission is visible and resumable; one silently left ACTIVE would be
        retried forever.
        """
        try:
            transition(mission, Lifecycle.PAUSED, reason=reason, now=now)
        except TransitionError:
            mission.state = Lifecycle.PAUSED
            mission.reason = reason
        mission.updated_at = now
        # The store failing is why we are here; do not mask the original problem.
        with contextlib.suppress(Exception):
            self.store.save_mission(mission, next_observation_at=None)


def observe_once(coordinator: Coordinator, mission_id: str) -> ObservationResult | None:
    """Observe one mission now, regardless of its schedule.

    What an "observe now" button calls. It still takes a lease, so pressing it cannot
    race a scheduled cycle into double-observing the same mission.
    """
    loaded = coordinator.store.get_mission(mission_id)
    if loaded is None:
        return None
    mission, _due = loaded
    now = coordinator.clock()
    epoch = coordinator.store.claim(mission_id, coordinator.holder, now=now,
                                    lease_s=coordinator.lease_seconds)
    if epoch is None:
        return None
    try:
        observation = coordinator.observer(mission)
    finally:
        coordinator.store.release(mission_id, coordinator.holder)
    return observation


__all__ = [
    "DEFAULT_INTERVAL_S",
    "LEASE_SECONDS",
    "Coordinator",
    "CycleResult",
    "ObservationResult",
    "Observer",
    "observe_once",
]
