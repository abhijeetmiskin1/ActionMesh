"""Restart reconciliation for autonomous missions.

A process that dies mid-work leaves three things behind, and each needs a different
honest answer rather than one blanket "recover it":

1. **A parked repair.** The execution and its graph are in the execution store. If the
   engine forgot the parked run (it lives in memory), an approval arriving after a
   restart would find nothing to resume. Reconciliation puts the run back so exactly one
   approval can still answer it — and marks the attempt interrupted if the graph is gone,
   because an approval for an operation nobody can name is not one anybody can honour.

2. **An attempt whose effect is unknown.** It was reserved or dispatching when the
   process died. The effect may have happened. The rule is never to re-dispatch it: the
   reconciler re-observes the resource and records what it found. If the condition holds
   now it was recovered; if it does not, the attempt failed and the budget stays spent.
   What it must not do is start a second repair on top of an effect nobody established.

3. **A running managed process.** A child survives its parent. Its row says "running"
   with a pid and a start-instant identity. Reconciliation re-reads the kernel and only
   keeps the row when the identity still matches; a pid alone is not evidence, because a
   pid is reused and a listening port can belong to anything.

Nothing here dispatches. It reads the world and records what it found, which is the one
thing a freshly started process can say without inventing.
"""

from __future__ import annotations

import contextlib
import time
from collections.abc import Callable
from typing import Any

from actionmesh.voiceos.continuum_mission import (
    Lifecycle,
    Mission,
    TransitionError,
    Verdict,
    record_observation,
    transition,
)
from actionmesh.voiceos.recovery import RecoveryState


def _loads_attempts(store: Any) -> list[dict[str, Any]]:
    getter = getattr(store, "unresolved_attempts", None)
    if not callable(getter):
        return []
    try:
        return list(getter())
    except Exception:
        return []


def _attempt_state(value: str) -> RecoveryState | None:
    try:
        return RecoveryState(str(value))
    except ValueError:
        return None


def _settle_attempt(
    store: Any, attempt_id: str, *, state: str, detail: str,
    after: dict[str, Any] | None = None,
) -> None:
    setter = getattr(store, "settle_attempt", None)
    if not callable(setter):
        return
    try:
        setter(attempt_id, state=state, detail=detail, now=time.time(), after=after)
    except TypeError:
        # A store without the optional observation still settles; the receipt will say
        # so rather than the attempt being left open.
        setter(attempt_id, state=state, detail=detail, now=time.time())
    except Exception:
        return


def _record_incident_outcome(
    store: Any, attempt: dict[str, Any], *, state: Any, detail: str, after: dict[str, Any]
) -> None:
    """Attach the settled attempt to the incident its proposal cited, when it had one.

    Best-effort: a store that cannot take the update must not turn a completed repair
    into an error after its effect landed.
    """
    incident_id = str(attempt.get("incident") or "")
    if not incident_id:
        return
    recorder = getattr(store, "record_incident_outcome", None)
    if not callable(recorder):
        return
    try:
        recorder(
            incident_id,
            attempt_id=str(attempt.get("attempt_id") or ""),
            state=state.value,
            execution_id=str(attempt.get("execution_id") or ""),
            action_id=str(attempt.get("action_id") or ""),
            detail=detail,
            after=after,
            now=time.time(),
        )
    except Exception:
        return

def _mark_readiness(store: Any, mission: Any, *, grace_s: float, now: float) -> None:
    """Record the start-up grace for a resource a restart found still coming up.

    Best-effort: a store that cannot record the window must not turn a settled attempt
    into an error. The deadline is absolute, so a further restart continues the countdown
    rather than restarting it.
    """
    marker = getattr(store, "mark_readiness_deadline", None)
    if not callable(marker):
        return
    with contextlib.suppress(Exception):
        marker(mission.mission_id, at=now + max(0.0, grace_s))

def _record_settled_receipt(
    store: Any, *, audit: Any, mission: Any, attempt: dict[str, Any]
) -> str:
    """Write one settled attempt's receipt into the audit chain.

    Best-effort in the same way the incident update is: a receipt that cannot be
    recorded must not turn a completed repair into an error after its effect landed.
    The receipt builder itself refuses a hollow attempt — no after-observation, no
    proposal digest — so an attempt that cannot be attributed simply gets no receipt.
    """
    from actionmesh.core.audit.recovery_receipt import record_settled_receipt

    try:
        return record_settled_receipt(
            store, audit=audit, mission=mission, attempt=attempt,
        )
    except Exception:
        return ""


def restore_parked_approvals(store: Any, engine: Any) -> dict[str, int]:
    """Put back the parked repairs an approval can still answer.

    The engine preserves a parked run across a restart only if it can reload the graph
    and context from its own store. When it cannot, the action id still needs an
    approval route that can name it, so the binding is closed and the mission is told
    the attempt is interrupted. When it can, the paired attempt is marked
    ``waiting_approval`` so a receipt can still bind the decision to its mission.
    """
    summary = {"restored": 0, "interrupted": 0}
    for attempt in _loads_attempts(store):
        state = _attempt_state(attempt.get("state", ""))
        if state is not RecoveryState.WAITING_APPROVAL:
            continue
        action_id = str(attempt.get("action_id") or "")
        if not action_id:
            summary["interrupted"] += 1
            _settle_attempt(
                store, attempt["attempt_id"], state=RecoveryState.INTERRUPTED.value,
                detail="the parked repair names no action, so no approval can answer it",
            )
            continue
        parked: list[dict[str, Any]] = list(
            getattr(engine, "awaiting_approval", lambda: [])()
        )
        still_parked = any(
            candidate.get("action_id") == action_id
            for entry in parked
            for candidate in entry.get("actions", [])
        )
        if still_parked:
            summary["restored"] += 1
            continue
        summary["interrupted"] += 1
        _settle_attempt(
            store, attempt["attempt_id"], state=RecoveryState.INTERRUPTED.value,
            detail=(
                "the parked execution did not survive the restart, so its approval can "
                "no longer be honoured"
            ),
        )
        binding = None
        look = getattr(store, "action_binding", None)
        if callable(look):
            try:
                binding = look(action_id)
            except Exception:
                binding = None
        if binding and str(binding.get("state")) == "pending":
            claim = getattr(store, "claim_action_decision", None)
            if callable(claim):
                with contextlib.suppress(Exception):
                    claim(action_id, decision="interrupted", now=time.time())
    return summary


async def reconcile_attempts(
    store: Any,
    *,
    observer: Any,
    clock: Callable[[], float] = time.time,
    readiness_grace_s: float = 0.0,
    poll_s: float = 0.5,
    origin: str = "restart",
    audit: Any = None,
) -> dict[str, Any]:
    """Re-observe the resources behind attempts whose outcome a caller lost sight of.

    Never re-dispatches. The re-observation decides: ``MET`` means the effect happened
    after all and the attempt is recorded recovered; ``VIOLATED`` means it did not and
    the attempt failed; anything else is left ``UNKNOWN`` rather than guessed at.

    ``origin`` says *why* the outcome was not already recorded, and it is what the
    recorded detail says. One function settles both an attempt a crashed process lost and
    an approved dispatch whose effect the live process is about to verify — and it used
    to label every one of them "a repair was in flight when the process stopped". A
    person reading an incident then saw a backend crash that never happened.

    ``readiness_grace_s`` matters when this runs immediately after a dispatch rather
    than after a restart: a managed service that was just started has not bound its
    port yet, and a single look would record a perfectly good repair as unknown. The
    wait is bounded and observes repeatedly, exactly as the recovery runner's own
    verification does — a repair must not be judged by the first instant of startup.

    ``audit`` is the chain the settled attempt's receipt is written into. When it is
    absent nothing is recorded, which keeps the reconciler usable where there is no
    chain to write to. When it is present the receipt is written once, at the moment the
    attempt becomes settled — so the receipt is durable evidence rather than a document
    rebuilt on demand.
    """
    summary: dict[str, Any] = {"examined": 0, "recovered": 0, "failed": 0, "unknown": 0,
                               "origin": origin}
    attempts = [
        attempt for attempt in _loads_attempts(store)
        if (_attempt_state(attempt.get("state", "")) or RecoveryState.UNKNOWN)
        in {RecoveryState.RESERVED, RecoveryState.DISPATCHING, RecoveryState.DISPATCHED,
            RecoveryState.VERIFYING}
    ]
    for attempt in attempts:
        summary["examined"] += 1
        loaded = store.get_mission(attempt.get("mission_id") or "")
        if loaded is None:
            _settle_attempt(
                store, attempt["attempt_id"], state=RecoveryState.UNKNOWN.value,
                detail="the mission behind this attempt is no longer stored",
            )
            summary["unknown"] += 1
            continue
        mission, due = loaded
        observed = await _observe(observer, mission)
        if readiness_grace_s > 0 and observed.verdict is Verdict.VIOLATED:
            observed = await _observe_until_ready(
                observer, mission, clock=clock, grace_s=readiness_grace_s, poll_s=poll_s,
            )
        # The readiness window must be *recorded*, not just observed. The coordinator's
        # own dispatch path writes a deadline, so the cycle after it does not repair a
        # service that is still starting. Reconciliation had no equivalent: it waited
        # for the resource, found it still unhealthy, and then left no record — so the
        # very next cycle proposed a second repair for the same fault. After a restart
        # that meant two attempts and two process launches for one failure.
        #
        # Written *before* the attempt settles, because settling saves the mission row
        # and would otherwise overwrite the deadline that was just set. The window has
        # to be in force the moment the attempt closes.
        if readiness_grace_s > 0:
            _mark_readiness(store, mission, grace_s=readiness_grace_s, now=clock())
        state, detail = _outcome(observed, origin=origin)
        _settle_attempt(store, attempt["attempt_id"], state=state.value, detail=detail,
                        after=observed.as_dict())
        # The receipt is written here, at the one place both settlement paths converge —
        # the runner's direct dispatch and the approval-resumed one — so every settled
        # attempt gets durable evidence rather than only the ones a reader later asks
        # the GET route to rebuild. Best-effort: an attempt whose evidence is hollow
        # gets no receipt, and a failure to record one must not turn a completed repair
        # into an error after its effect landed.
        if audit is not None:
            _record_settled_receipt(store, audit=audit, mission=mission, attempt=attempt)
        # Tell the incident what became of the repair that answered it. Both settle paths
        # end here — the runner's own dispatch and an approval-resumed one — so this is
        # the one place that covers an approval-gated recovery, which the runner's direct
        # path never sees. A repair that worked does not rewrite the incident's
        # conclusion; that is the diagnosis's, and it stays as it was.
        _record_incident_outcome(store, attempt, state=state, detail=detail,
                                 after=observed.as_dict())
        if state is RecoveryState.RECOVERED:
            summary["recovered"] += 1
        elif state is RecoveryState.FAILED:
            summary["failed"] += 1
        else:
            summary["unknown"] += 1
        try:
            record_observation(mission, observed.verdict, evidence=observed.evidence, now=clock())
            _reflect(mission, state, detail, due=due, now=clock())
            store.save_mission(mission, next_observation_at=due)
        except TransitionError:
            pass
    return summary


async def _observe_until_ready(
    observer: Any, mission: Any, *, clock: Callable[[], float], grace_s: float, poll_s: float,
) -> Any:
    """Look again until the resource answers or the start-up grace expires.

    A service that was dispatched a moment ago is still binding its port. Without this,
    the first look records a working repair as unknown, the mission escalates, and the
    attempt is spent for nothing — which is exactly what a live acceptance caught.

    The wait ends on ``MET`` — that is the answer. ``UNKNOWN`` keeps waiting inside the
    grace, because a managed process started a moment ago has no verified row yet and
    reports not-established, not unconfirmed; treating the two the same ended the wait
    at once and recorded a working repair as unknown.
    """
    import asyncio

    deadline = clock() + max(0.0, grace_s)
    observed = await _observe(observer, mission)
    for _ in range(10_000):
        if observed.verdict is Verdict.MET or clock() >= deadline:
            break
        await asyncio.sleep(max(0.05, poll_s))
        observed = await _observe(observer, mission)
    return observed


async def _observe(observer: Any, mission: Mission) -> Any:
    from actionmesh.voiceos.coordinator import ObservationResult
    from actionmesh.voiceos.recovery import _observe as observe_once

    try:
        return await observe_once(observer, mission)
    except Exception as exc:
        return ObservationResult(
            Verdict.UNKNOWN, reason=f"the observer failed: {type(exc).__name__}"
        )


def _outcome(observed: Any, *, origin: str = "restart") -> tuple[RecoveryState, str]:
    """What the fresh observation says about an attempt, in terms of why it was settled.

    ``origin`` is carried into the wording so the record matches what actually happened:
    an attempt lost to a backend crash and an approved dispatch whose effect is being
    verified are different events, and a reader must not be told the first when the
    second occurred.
    """
    was = {
        "restart": "a repair was in flight when the process stopped",
        "approval": "an approved repair was dispatched and is being verified",
    }.get(origin, "a repair was dispatched and is being verified")
    if observed.verdict is Verdict.MET:
        return (
            RecoveryState.RECOVERED,
            f"{was}; the resource is healthy now, observed independently",
        )
    if observed.verdict is Verdict.VIOLATED:
        return (
            RecoveryState.FAILED,
            f"{was} and the resource is still unhealthy; the attempt was not replayed",
        )
    return (
        RecoveryState.UNKNOWN,
        f"{was} and the resource could not be observed, so its outcome is unknown",
    )


def _reflect(
    mission: Mission, state: RecoveryState, detail: str, *, due: float | None, now: float
) -> None:
    """Move the mission to what the reconciled attempt implies, without re-dispatching."""
    target = {
        RecoveryState.RECOVERED: Lifecycle.ACTIVE,
        RecoveryState.FAILED: Lifecycle.ESCALATED,
        RecoveryState.UNKNOWN: Lifecycle.ESCALATED,
    }.get(state)
    if target is None:
        return
    try:
        transition(mission, target, reason=detail, now=now)
    except TransitionError:
        return
    del due


def reconcile_managed_processes(
    provider: Any, *, known_identity: Callable[[int, str | None], str] | None = None
) -> dict[str, Any]:
    """Re-read the kernel for every server the agent's ledger says is running.

    The registry keeps its records in memory, and a restart empties it — so the durable
    ledger is the only place that knows a child might still be running. This re-reads
    each recorded server through the same identity function the registry uses and
    reports, per server, whether the identity still matches, has gone, or cannot be
    confirmed.

    A row is adopted only on a positive identity match. A pid alone is never enough: the
    same number can belong to an unrelated process after a restart, and adopting it would
    hand "stop my server" the power to kill someone else's work.
    """
    observe = known_identity
    if observe is None:
        from actionmesh.agent.processes import observe_process

        def observe(pid: int, identity: str | None) -> str:  # type: ignore[misc]
            return observe_process(pid, identity)

    from actionmesh.agent.processes import ProcessObservation, ProcessRecord

    registry = getattr(provider, "processes", None)
    ledger = getattr(provider, "ledger", None)
    summary: dict[str, Any] = {
        "examined": 0, "running": 0, "gone": 0, "unknown": 0, "adopted": 0, "servers": [],
    }
    if ledger is None or registry is None:
        return summary
    list_running = getattr(ledger, "running_dispatches", None)
    rows: list[dict[str, Any]] = []
    if callable(list_running):
        try:
            rows = list(list_running())
        except Exception:
            rows = []
    for row in rows:
        summary["examined"] += 1
        kind = str(row.get("kind") or "")
        if kind != "server":
            continue
        pid = int(row.get("pid") or 0)
        identity = row.get("identity") or None
        observation = observe(pid, identity)
        entry = {
            "process_id": row.get("process_id") or "",
            "label": row.get("label") or "",
            "pid": pid,
            "observed": observation,
            "execution_id": row.get("execution_id") or "",
        }
        if observation == ProcessObservation.RUNNING:
            summary["running"] += 1
            # Only a server this registry does not already know is adopted, and only
            # under its recorded name, so the rows agree with the ledger rather than
            # creating a second record of the same child.
            name = str(row.get("label") or "").strip()
            existing = registry.find_server(name) if name else None
            if name and existing is None:
                record = ProcessRecord(
                    process_id=str(row.get("process_id") or ""),
                    kind="server",
                    label=name,
                    command=str(row.get("command") or ""),
                    pid=pid,
                    identity=identity,
                    pgid=int(row.get("pgid") or pid or 0),
                    execution_id=str(row.get("execution_id") or ""),
                    action_id=str(row.get("action_id") or ""),
                )
                adopt = getattr(registry, "adopt_reconciled", None)
                if callable(adopt) and adopt(record):
                    summary["adopted"] += 1
                    entry["adopted"] = True
                else:
                    entry["adopted"] = False
        elif observation == ProcessObservation.GONE:
            summary["gone"] += 1
        else:
            summary["unknown"] += 1
        summary["servers"].append(entry)
    return summary


__all__ = [
    "reconcile_attempts",
    "reconcile_managed_processes",
    "restore_parked_approvals",
]