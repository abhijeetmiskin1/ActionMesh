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

`readiness_hold_s` is the start-up grace a dispatched repair gets before the next
cycle may treat "not healthy yet" as a new violation. It is set from configuration and
written to the mission's own row, so a restart mid-grace continues waiting.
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
        readiness_hold_s: float = 0.0,
        describe_target: Any = None,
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
        #: Which registered service, and which revision of it, a repair would act on.
        #: Supplied so a proposal can bind to an exact definition: an approval is a
        #: decision about one operation on one definition, not a standing licence.
        self.describe_target = describe_target
        #: How long a just-dispatched repair keeps the mission in a "still starting"
        #: hold. Without it, the next cycle observes a service that is still binding and
        #: reads it as a fresh violation — dispatching a second start over the first.
        self.readiness_hold_s = max(0.0, float(readiness_hold_s))
        #: The version each in-flight mission had when this cycle read it, so a save can
        #: be compared against what was actually loaded rather than the mutated object.
        self._read_versions: dict[str, float] = {}
        #: The fault the most recent observation attributed, if any. Set per observation
        #: and read by the recovery path so a proposal can say why it proposes.
        self.last_fault: str = ""
        #: The incident the most recent violation opened or continued, and why one could
        #: not be recorded. Both are read by the API so a mission's account is auditable.
        self.last_incident: str = ""
        self.last_incident_error: str = ""
        #: ``populate_graph() -> dict``, when this deployment has a resource graph to
        #: keep current. Absent means the cycle observes without one, which is correct
        #: for a deployment that registers no services.
        self.populate_graph: Any = None
        self.last_population: dict[str, Any] = {}

    # -- one cycle ---------------------------------------------------------
    def cycle(self, *, limit: int = 25) -> CycleResult:
        """Observe every due mission this worker may drive.

        Returns what it did. Never raises for a per-mission problem: a mission whose
        observation failed is recorded in ``failed`` and the cycle continues, because
        the other missions are somebody's actual objective.
        """
        result = CycleResult()
        now = self.clock()
        # Keep the resource graph current with what the registries already know. Cheap,
        # idempotent, and done once per cycle rather than per mission so a hundred
        # missions do not populate it a hundred times.
        self._populate_graph()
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
        # The version this cycle read. Anything the cycle does afterwards advances the
        # in-memory ``updated_at``, so the stored row can only be compared against the
        # value it had when it was loaded — captured here, before the first mutation.
        self._read_versions[mission.mission_id] = mission.updated_at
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
        # The fault the observer attributed travels with the observation. Without this,
        # every proposal carried an empty fault and CausalXRay could never attribute one
        # — the reason it was always "unknown cause".
        self.last_fault = observation.fault

        next_at = now + self.interval_s
        if observation.verdict is Verdict.MET:
            self._close_incident(mission)
            self._settle(mission, Lifecycle.ACTIVE, next_at, result)
        elif observation.verdict is Verdict.VIOLATED and self._still_starting(mission, now):
            # The service a repair just started has not finished starting. This is not
            # permission to repair again, and not a recovered service either: keep the
            # mission active, look again soon, and say why in the reason.
            mission.reason = (
                "a repair was dispatched recently and the resource is still starting"
            )
            self._settle(mission, Lifecycle.ACTIVE, now + min(self.interval_s, 2.0), result)
        elif observation.verdict is Verdict.VIOLATED:
            # The violation opens (or continues) an incident, so the attempt it leads to
            # can cite one and a person sees one failure rather than one per cycle.
            self._record_incident(mission, observation)
            self._on_violation(mission, next_at, result, now=now)
        else:
            # UNKNOWN, CONFLICTING and PARTIAL are not failures of the resource. They
            # say the evidence does not settle it, so the mission keeps looking rather
            # than repairing something nobody established is broken.
            self._settle(mission, Lifecycle.ACTIVE, next_at, result)

    def _on_violation(self, mission: Mission, next_at: float, result: CycleResult,
                      *, now: float) -> None:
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
        # A repair already parked for approval is *this* mission's open decision. The
        # next cycle still observes a violation — nothing has been repaired yet, by
        # design — and proposing again would spend a second attempt on the same
        # problem and put two approvals in front of a person for one fault. Found live:
        # a managed-service mission burned its whole budget before anyone approved.
        if self._awaiting_decision(mission):
            self._settle(mission, Lifecycle.WAITING_APPROVAL, next_at, result)
            return
        # An equivalent attempt that is already in progress -- reserved, dispatching,
        # dispatched or awaiting independent verification -- is this mission's open
        # recovery. Proposing again would put a second attempt (and, if approved, a
        # second effect) in front of a person for one fault. The time-based start-up
        # grace below covers the first few seconds; this guard covers the rest of the
        # window, so a long verification or a service that heals slower than the grace
        # still cannot produce a redundant proposal. It reads durable attempt state, so
        # it holds across a restart.
        if self._attempt_in_progress(mission):
            mission.reason = (
                "an equivalent repair is already in progress; not proposing another"
            )
            self._settle(mission, Lifecycle.ACTIVE, now + min(self.interval_s, 2.0), result)
            return
        # A repair that was just dispatched has not had time to take effect. This guard
        # belongs here, not only on the sibling branch above: the moment an approval is
        # consumed, `_awaiting_decision` becomes false and the resource is *still*
        # starting, so without this the very next cycle proposed a second repair for the
        # same fault — two attempts and two process launches for one failure, found live
        # in the restart acceptance.
        if self._still_starting(mission, now):
            mission.reason = (
                "a repair was dispatched recently and the resource is still starting"
            )
            self._settle(mission, Lifecycle.ACTIVE, now + min(self.interval_s, 2.0), result)
            return
        # A per-mission recovery cooldown delays a *dispatch*, not a proposal. After a
        # repair is dispatched, the resource may fail again before the operator's
        # cooldown has elapsed — a restart that flaps, or an upstream that dies twice.
        # Dispatching again inside the window is exactly the recovery storm cooldown
        # exists to stop. This only ever *delays*: the budget, policy and approval gates
        # above and below still decide whether a repair may happen at all, so a cooldown
        # can never authorize anything. Measured from the durable last_repair_at, it
        # survives a restart, and it is distinct from budget (time, not count) and from
        # pending approval (that guard returns before reaching here).
        remaining = mission.cooldown_remaining(now=now)
        if remaining > 0:
            mission.reason = (
                f"a repair was dispatched recently; the recovery cooldown has "
                f"{remaining:.0f}s left before another may be proposed"
            )
            # Look again when the cooldown ends (or at the normal cadence, whichever is
            # sooner), so the mission resumes promptly rather than waiting a full cycle.
            self._settle(mission, Lifecycle.ACTIVE,
                         now + min(remaining, self.interval_s), result)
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
        from actionmesh.voiceos.recovery import RecoveryState, propose

        fault = str(getattr(self, "last_fault", "") or "")
        incident = str(getattr(self, "last_incident", "") or "")
        proposal = propose(
            mission,
            fault=fault,
            evidence=mission.evidence[-3:],
            known=self._known_capability(),
            resolve_target=self._resolve_target(),
            checks=getattr(self, "checks", None),
            incident=incident,
            describe_target=getattr(self, "describe_target", None),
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
        if attempt.state is RecoveryState.RECOVERED:
            # A synchronous repair that recovered has already been re-observed as met.
            # The attempt's own detail still names the fault it answered; leaving that as
            # the mission's reason made the UI show "observed as not holding" next to a
            # `met` verdict. Say what is true now.
            mission.reason = (
                "an approved repair was dispatched and is being verified; the resource "
                "is healthy now, observed independently"
            )
        # A repair that was actually dispatched gets a start-up grace. Until it expires
        # the next cycles treat "not healthy yet" as in-progress rather than as a new
        # violation, so a slow-binding service is not started twice.
        #
        # The state is the one the runner *returns*: a synchronous `attempt_now` has
        # already run the after-observation, so a successful dispatch reads RECOVERED —
        # and a slow start reads FAILED. Watching for "dispatched"/"verifying" (states
        # only a crash leaves behind) meant the grace was never granted, and
        # ACTIONMESH_MISSION_READINESS_S did nothing on this path.
        if attempt.state in {RecoveryState.DISPATCHED, RecoveryState.VERIFYING,
                             RecoveryState.RECOVERED, RecoveryState.FAILED,
                             RecoveryState.WAITING_APPROVAL}:
            # WAITING_APPROVAL belongs here for the same reason. A repair that parks
            # for a person has already been *dispatched* — the effect happened, or is
            # about to — and the service it started is not yet healthy. Without the
            # window for this state, the cycle after the approval was consumed saw the
            # still-starting service and proposed a second repair for the same fault.
            self._start_readiness_grace(mission)
        if attempt.state.value == "interrupted":
            # The dispatch may have happened. Leaving the mission active would let the
            # next cycle repair again over an effect nobody established.
            self._escalate(mission, f"a repair was interrupted: {attempt.detail}",
                           next_at, result)
            return
        self._settle(mission, Lifecycle.ACTIVE, next_at, result)

    def _populate_graph(self) -> None:
        """Refresh the resource graph from the project store's own registrations.

        Failures are recorded, never raised: the graph is an aid to deciding what to look
        at, and a cycle must observe regardless of whether it could be written.
        """
        populate = getattr(self, "populate_graph", None)
        if not callable(populate):
            return
        try:
            self.last_population = populate()
        except Exception as exc:
            self.last_population = {"error": f"{type(exc).__name__}: {exc}"}

    def _record_incident(self, mission: Mission, observation: ObservationResult) -> None:
        """Open or continue the incident this violation belongs to.

        Best-effort by design: a mission must keep observing even when its incident
        cannot be written, so a store failure is recorded on the coordinator rather than
        raised. The id is kept for the same cycle's proposal to cite.
        """
        from actionmesh.voiceos.incidents import open_or_continue

        try:
            incident = open_or_continue(
                self.store, mission=mission, fault=observation.fault,
                detail=observation.reason or "the goal does not hold", now=self.clock(),
            )
        except Exception as exc:
            self.last_incident = ""
            self.last_incident_error = f"{type(exc).__name__}: {exc}"
            return
        self.last_incident = str(incident.get("incident_id") or "")
        self.last_incident_error = ""

    def _close_incident(self, mission: Mission) -> None:
        """Close the mission's open incident once the goal holds again."""
        from actionmesh.voiceos.incidents import resolve

        try:
            resolve(self.store, mission=mission, now=self.clock())
        except Exception:
            # Nothing to do about a close that failed; the next healthy cycle retries.
            return

    def _known_capability(self) -> Any:
        """Whether a capability is registered, as the recovery module asks it."""
        return self.known

    def _resolve_target(self) -> Any:
        return self.resolve_target

    def _awaiting_decision(self, mission: Mission) -> bool:
        """Whether this mission already has a repair parked for a person's answer."""
        getter = getattr(self.store, "pending_actions_for", None)
        if not callable(getter):
            return False
        try:
            return bool(getter(mission.mission_id))
        except Exception:
            return False

    def _attempt_in_progress(self, mission: Mission) -> bool:
        """Whether an equivalent repair is durably in progress (not yet settled).

        Reads the attempt journal rather than a time window. A repair that is reserved,
        dispatching, dispatched or awaiting verification has already been *proposed* and
        is the mission's one open recovery; the coordinator must not propose another for
        the same fault until it settles. Reads durable state, so it survives a restart.
        """
        getter = getattr(self.store, "attempts_for", None)
        if not callable(getter):
            return False
        in_progress = {"proposed", "waiting_approval", "authorized", "reserved",
                       "dispatching", "dispatched", "verifying"}
        try:
            attempts = getter(mission.mission_id, limit=1)
        except Exception:
            return False
        return bool(attempts) and str(attempts[0].get("state") or "") in in_progress

    def _still_starting(self, mission: Mission, now: float) -> bool:
        """Whether a recent repair's start-up grace has not expired yet."""
        if self.readiness_hold_s <= 0:
            return False
        remaining = None
        getter = getattr(self.store, "readiness_remaining", None)
        if callable(getter):
            try:
                # The same clock that wrote the deadline; a store reading wall-clock
                # time here compared two timescales and the grace never applied.
                remaining = getter(mission.mission_id, now=now)
            except TypeError:
                try:
                    remaining = getter(mission.mission_id)
                except Exception:
                    remaining = None
            except Exception:
                remaining = None
        if remaining is None:
            return False
        return float(remaining) > 0.0

    def _start_readiness_grace(self, mission: Mission) -> None:
        """Mark the moment a dispatched repair's start-up grace expires."""
        if self.readiness_hold_s <= 0:
            return
        marker = getattr(self.store, "mark_readiness_deadline", None)
        if not callable(marker):
            return
        with contextlib.suppress(Exception):
            marker(mission.mission_id, at=self.clock() + self.readiness_hold_s)

    def _settle(self, mission: Mission, to: Lifecycle, next_at: float,
                result: CycleResult) -> None:
        try:
            transition(mission, to, now=self.clock())
        except TransitionError:
            mission.state = to
            mission.updated_at = self.clock()
        self._save(mission, next_at=next_at)
        result.transitions.append((mission.mission_id, mission.state.value))

    def _save(self, mission: Mission, *, next_at: float | None, readiness: float | None = None) -> None:
        """Persist this cycle's outcome without overwriting a concurrent writer.

        A cycle reads the mission, and a repair inside it advances the same row through
        a separate transaction (spending an attempt). Saving this object blindly would
        write the pre-repair version back and refund the attempt. When the compare fails
        the stored mission is re-read and this cycle's intent re-applied to it, so the
        schedule still lands and nothing is rolled back.
        """
        guard = getattr(self.store, "save_mission_if_current", None)
        if not callable(guard):
            self.store.save_mission(mission, next_observation_at=next_at)
            return
        expected = self._read_versions.pop(mission.mission_id, mission.updated_at)
        if guard(mission, expected_updated_at=expected, next_observation_at=next_at,
                 readiness_wait=readiness):
            return
        loaded = self.store.get_mission(mission.mission_id)
        if loaded is None:
            return
        stored, _ = loaded
        # Another writer has a newer row. Re-apply only what this cycle concluded *after*
        # the row it read — never data that row already supersedes.
        #
        # This used to write this cycle's whole object back. Because every settled
        # observation advances `updated_at`, that conflict was the *normal* path, and a
        # stale "met" overwrote a fresher "violated" on every later cycle: a stopped
        # service stayed reported as healthy and the mission never noticed. The verdict
        # is an observation, so the newer one wins.
        if (mission.verdict_at or 0.0) > (stored.verdict_at or 0.0):
            stored.verdict = mission.verdict
            stored.verdict_at = mission.verdict_at
        stored.repairs = max(stored.repairs, mission.repairs)
        stored.reason = mission.reason or stored.reason
        if mission.state is not stored.state:
            with contextlib.suppress(TransitionError):
                transition(stored, mission.state, reason=mission.reason, now=self.clock())
        if not guard(stored, expected_updated_at=stored.updated_at,
                     next_observation_at=next_at, readiness_wait=readiness):
            self.store.save_mission(stored, next_observation_at=next_at)

    def _wait_for_approval(self, mission: Mission, next_at: float,
                           result: CycleResult) -> None:
        try:
            transition(mission, Lifecycle.WAITING_APPROVAL,
                       reason="a repair needs approval before it can run", now=self.clock())
        except TransitionError:
            return
        self._save(mission, next_at=next_at)
        result.transitions.append((mission.mission_id, mission.state.value))

    def _escalate(self, mission: Mission, reason: str, next_at: float,
                  result: CycleResult) -> None:
        try:
            transition(mission, Lifecycle.ESCALATED, reason=reason, now=self.clock())
        except TransitionError:
            return
        # An escalated mission keeps its schedule: the escalation is for a person to
        # read, and the mission may still recover on its own if the resource does.
        self._save(mission, next_at=next_at)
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
