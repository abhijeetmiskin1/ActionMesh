"""Recovery — propose, authorize, dispatch, and only then call it recovered.

The coordinator observes and records a verdict. This is what happens next: a violated
mission may produce a *proposal*, a person may approve it, and only then is anything
dispatched — through the same executor every other action uses.

The order below is the whole point, and each step exists because skipping it produces a
specific bad outcome:

1. **Propose** only for a capability this deployment registers, with arguments the
   registry validates. A proposal is data; it authorizes nothing.
2. **Persist** the proposal with a digest over its consequential fields, so the thing
   approved is the thing dispatched.
3. **Wait** for a person when the policy says so. Seeing a violation is not consent.
4. **Re-observe before dispatch.** A service that recovered on its own while the
   approval was pending must not be restarted — the user approved fixing something
   broken, and it is not broken any more.
5. **Reserve** the attempt atomically, so two workers cannot both spend it.
6. **Dispatch** through the existing engine and record the execution id before awaiting.
7. **Re-observe after** the execution settles, and decide the mission's verdict from
   that fresh observation — never from the execution's own success.

A successful command that leaves the service unhealthy is a failed recovery, and the
attempt stays spent. Reporting otherwise is the "marked it fixed because the command
exited 0" failure the whole platform exists to prevent.
"""

from __future__ import annotations

import contextlib
import hashlib
import json
import time
import uuid
from dataclasses import dataclass, field
from enum import StrEnum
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
from actionmesh.voiceos.coordinator import ObservationResult, Observer


class RecoveryState(StrEnum):
    """Where one recovery attempt is. Dispatch, completion and verification are separate.

    Collapsing them is how "the command returned" becomes "the service recovered", so
    ``DISPATCHED`` never becomes ``RECOVERED`` without a fresh observation in between.
    """

    PROPOSED = "proposed"
    WAITING_APPROVAL = "waiting_approval"
    AUTHORIZED = "authorized"
    RESERVED = "reserved"
    DISPATCHING = "dispatching"
    DISPATCHED = "dispatched"
    VERIFYING = "verifying"
    RECOVERED = "recovered"
    FAILED = "failed"
    UNKNOWN = "unknown"
    INTERRUPTED = "interrupted"
    ESCALATED = "escalated"
    CANCELLED = "cancelled"

    @property
    def settled(self) -> bool:
        return self in {
            RecoveryState.RECOVERED, RecoveryState.FAILED, RecoveryState.UNKNOWN,
            RecoveryState.INTERRUPTED, RecoveryState.ESCALATED, RecoveryState.CANCELLED,
        }


#: The most times one verification will re-observe before giving up, whatever the
#: configured grace. Only reached by a clock that does not advance; the deadline ends
#: the wait in every real deployment.
_MAX_READINESS_POLLS = 10_000

#: The capabilities a build may use to restore a service, in preference order. Naming
#: them here rather than accepting one from a caller keeps "what can be repaired" a
#: property of this build instead of a property of whatever asked.
#:
#: Deliberately small and registered: a recovery is a restart of a managed service or
#: process this deployment already runs, not an arbitrary command.
_RECOVERY_CAPABILITIES: dict[str, tuple[str, ...]] = {
    "http_service": ("device.service.restart", "device.server.start"),
    "managed_process": ("device.server.start",),
    # A native app that is expected to be running is repaired by launching it. The
    # capability is registered only when the operator enabled native apps, which is
    # why the table is consulted alongside the registry rather than assumed present.
    "app_running": ("device.app.launch_native",),
}


def proposal_digest(action_type: str, parameters: dict[str, Any], mission_id: str) -> str:
    """A digest over the consequential fields of a proposal.

    Parameters are part of it because "restart the api" for a different service is a
    different approval. The mission id is part of it so an approval cannot be lifted
    from one mission's proposal to another's.
    """
    material = json.dumps(
        {"mission": mission_id, "action": action_type, "parameters": parameters},
        sort_keys=True, separators=(",", ":"), ensure_ascii=False, default=str,
    )
    return hashlib.sha256(material.encode("utf-8")).hexdigest()


@dataclass
class Proposal:
    """A proposed repair, with everything an approver needs to judge it.

    ``reason`` is the diagnosis in a sentence — why this action for this resource. A
    proposal that cannot say why is not reviewable.
    """

    proposal_id: str
    mission_id: str
    action_type: str
    parameters: dict[str, Any]
    resource: str
    device_id: str = ""
    reason: str = ""
    fault: str = ""
    evidence: tuple[str, ...] = ()
    expected: str = ""
    requires_approval: bool = True
    created_at: float = field(default_factory=time.time)
    #: The incident this proposal answers, when one was recorded. A receipt cites it, so
    #: the repair is bound to the condition a person was actually told about.
    incident: str = ""
    #: The registered service this repair acts on, and the exact definition revision
    #: it was prepared against. An approval authorises one operation on one definition:
    #: if the service is redefined while the decision is pending, resuming would launch
    #: a program nobody reviewed, so the dispatch boundary compares these with what the
    #: service actually is now and refuses a mismatch.
    service_id: str = ""
    service_revision: int = 0
    #: A unique key for *this dispatch*. The proposal digest identifies the operation and
    #: must stay stable so an approval binds to it, but it cannot identify the attempt:
    #: two repairs of one condition share a digest, and an executor that deduplicates on
    #: it replays the first as a cached success. Set by the runner at dispatch time.
    attempt_key: str = ""

    @property
    def digest(self) -> str:
        return proposal_digest(self.action_type, self.parameters, self.mission_id)

    def as_dict(self) -> dict[str, Any]:
        return {
            "proposal_id": self.proposal_id,
            "mission_id": self.mission_id,
            "action_type": self.action_type,
            "parameters": dict(self.parameters),
            "resource": self.resource,
            "device_id": self.device_id,
            "reason": self.reason,
            "fault": self.fault,
            "evidence": list(self.evidence),
            "expected": self.expected,
            "requires_approval": self.requires_approval,
            "incident": self.incident,
            "service_id": self.service_id,
            "service_revision": self.service_revision,
            "digest": self.digest,
            "created_at": self.created_at,
        }


@dataclass
class RecoveryAttempt:
    """The durable record of one attempt, from proposal to verdict."""

    attempt_id: str
    proposal: Proposal
    state: RecoveryState = RecoveryState.PROPOSED
    approval_id: str = ""
    execution_id: str = ""
    #: The action id an approval matches on. Minted by the engine inside the parked
    #: execution, so it is the only thing that can authorise *this* repair.
    action_id: str = ""
    #: The observation that triggered it and the one that judged it. Both are kept:
    #: a receipt that only shows the after-state cannot show that anything changed.
    before: dict[str, Any] = field(default_factory=dict)
    after: dict[str, Any] = field(default_factory=dict)
    detail: str = ""
    created_at: float = field(default_factory=time.time)
    updated_at: float = field(default_factory=time.time)

    @property
    def mission_id(self) -> str:
        return self.proposal.mission_id

    def as_dict(self) -> dict[str, Any]:
        return {
            "attempt_id": self.attempt_id,
            "proposal": self.proposal.as_dict(),
            "state": self.state.value,
            "approval_id": self.approval_id,
            "execution_id": self.execution_id,
            "action_id": self.action_id,
            "before": dict(self.before),
            "after": dict(self.after),
            "detail": self.detail,
            "created_at": self.created_at,
            "updated_at": self.updated_at,
        }


def propose(
    mission: Mission,
    *,
    fault: str,
    evidence: tuple[str, ...] = (),
    known: Any,
    resolve_target: Any,
    checks: Any = None,
    incident: str = "",
    describe_target: Any = None,
) -> Proposal | None:
    """Build a repair proposal for ``mission``, or ``None`` when none is supported.

    The capability is chosen from what this deployment registers and what the mission's
    contract type can be repaired by. When nothing matches, the caller escalates: a
    generic "run this command" fallback is exactly what this system must not have.
    """
    contract = str(mission.success_conditions[0].get("kind") if mission.success_conditions else "")
    candidates = _RECOVERY_CAPABILITIES.get(contract, ())
    if not callable(resolve_target):
        return None
    # Each candidate is resolved *against its own schema*, because a start takes the
    # command and working directory while a status takes the health path. Resolving
    # once and reusing the result for whichever action was picked is how a repair got
    # dispatched with arguments its capability could not accept.
    for action_type in candidates:
        if not known(action_type):
            continue
        parameters = _arguments_for(mission, action_type, resolve_target, checks)
        if parameters is None:
            # The resolver could not build arguments this capability accepts — an
            # unavailable resource, or a schema mismatch. Try the next candidate
            # rather than dispatching something that cannot run.
            continue
        # The revision this repair is prepared against, read from the same authority
        # the arguments came from. Left empty when the caller cannot say — an empty
        # revision fails the dispatch check rather than passing it silently.
        service_id, service_revision = "", 0
        if callable(describe_target):
            try:
                described = describe_target(mission, action_type) or {}
            except Exception:
                described = {}
            if isinstance(described, dict):
                service_id = str(described.get("service_id") or "")
                try:
                    service_revision = int(described.get("revision") or 0)
                except (TypeError, ValueError):
                    service_revision = 0
        return Proposal(
            proposal_id=f"prop_{uuid.uuid4().hex[:12]}",
            mission_id=mission.mission_id,
            action_type=action_type,
            parameters=parameters,
            resource=mission.resources[0] if mission.resources else "",
            device_id=mission.device_id,
            service_id=service_id,
            service_revision=service_revision,
            reason=_describe(fault, parameters),
            fault=fault,
            evidence=evidence,
            expected=f"{contract} holds after the repair",
            requires_approval=mission.recovery is RecoveryPolicy.APPROVAL_REQUIRED,
            incident=incident,
        )
    return None


def _arguments_for(
    mission: Mission, action_type: str, resolve_target: Any, checks: Any = None
) -> dict[str, Any] | None:
    """Arguments for one capability, validated against that capability's schema.

    The resolver returns the parameters it believes the action takes; validating them
    here means an unbuildable proposal is refused at *proposal* time rather than after
    an approval has been granted and a repair attempt reserved. A user is never asked to
    approve an operation that could not run.

    ``checks`` is the registry's own validator when the caller supplies one. Using it
    rather than a copy is the point: the schema enforced here is the schema the executor
    will enforce, so the two cannot disagree about what a valid repair looks like.
    """
    try:
        resolved = resolve_target(mission, action_type)
    except TypeError:
        # A resolver whose signature does not match this call is a wiring defect, not
        # an unresolvable resource. Swallowing it as "no proposal" is how a mismatched
        # signature looked like a policy refusal for an entire session. Let it out.
        raise
    except Exception:
        return None
    if not isinstance(resolved, dict) or not resolved:
        return None
    if checks is not None:
        try:
            checks(action_type, resolved)
        except Exception:
            return None
    return resolved


def _describe(fault: str, parameters: dict[str, Any]) -> str:
    """Why this repair, for the person approving it.

    Written from the observed fault rather than from a template that would read the
    same for every incident — an approver deciding whether to act needs to know what
    was seen, and "restart the service" alone does not say why.
    """
    name = str(parameters.get("name") or parameters.get("service_id") or "the service")
    if fault == "process_exited":
        return f"{name} is not running; restarting it restores the managed process"
    if fault == "service_unreachable":
        return f"{name} is not answering; restarting it restores the endpoint"
    if fault == "wrong_response":
        return f"{name} answers but not as its contract expects; a restart may restore it"
    return f"{name} is not in its expected state; restarting it is the eligible repair"


class RecoveryRunner:
    """Drives one recovery attempt through the real pipeline.

    It deliberately holds no policy of its own: it asks the caller's ``authorize``
    whether the proposal may run, and it dispatches through the caller's ``execute``.
    Everything about authority stays in the components that already own it.
    """

    def __init__(
        self,
        *,
        store: Any,
        observer: Observer,
        execute: Any,
        authorize: Any,
        clock: Any = time.time,
        readiness_grace_s: float = 0.0,
        readiness_poll_s: float = 0.5,
        dependency_check: Any = None,
    ) -> None:
        self.store = store
        self.observer = observer
        self.execute = execute
        self.authorize = authorize
        self.clock = clock
        #: How long a passed ``start`` gets, from dispatch, before "not healthy yet" is
        #: read as a failed recovery. Zero keeps the old immediate-verify behaviour for
        #: a caller that does not want the wait.
        self.readiness_grace_s = max(0.0, float(readiness_grace_s))
        #: Between observations during the grace. Bounded so a mission never spins.
        self.readiness_poll_s = max(0.05, float(readiness_poll_s))
        #: ``dependency_check(mission) -> dict | None``: something this resource needs
        #: that is observed down, or ``None``. Injected because only the API layer holds
        #: the project store and the latest service status, and a runner that read them
        #: itself would be a second place that decides what a dependency is.
        self.dependency_check = dependency_check
        #: Why the last dependency check could not answer, when it could not. Kept so a
        #: gate that never fires is distinguishable from one with nothing to say.
        self.last_dependency_error: str = ""

    def _blocked_by_dependency(self, mission: Mission) -> dict[str, Any] | None:
        """A declared dependency that is observed down, or ``None``.

        Best-effort and fail-open *on inability to check*, fail-closed on evidence: a
        check that raises says nothing about the dependency and does not block, while a
        check that answers "this one is stopped" does.

        A failure is recorded rather than swallowed. It used to vanish, which made a
        dependency gate that never fired indistinguishable from one that had nothing to
        say — and an unverified status read is exactly the case that silently disabled
        this protection.
        """
        if not callable(self.dependency_check):
            return None
        try:
            return self.dependency_check(mission)
        except Exception as exc:
            self.last_dependency_error = f"{type(exc).__name__}: {exc}"
            return None

    def _persist(self, record: RecoveryAttempt) -> None:
        """Write the attempt where a restart will find it. Never fatal to the attempt.

        A store that cannot record the attempt must not turn a real dispatch into a
        phantom: the effect has already happened by the time most of these are written,
        so a failure to journal is reported on the record and never used to unwind a
        decision.
        """
        save = getattr(self.store, "save_attempt", None)
        if not callable(save):
            return
        try:
            save(record)
        except Exception as exc:
            record.detail = (
                f"{record.detail}; the attempt could not be journalled "
                f"({type(exc).__name__})"
            ).strip("; ")

    def _link(self, record: RecoveryAttempt, mission: Mission) -> bool:
        """Bind the parked action to its mission, or say why the repair must not stand."""
        link = getattr(self.store, "link_action", None)
        if not callable(link) or not record.action_id:
            # An action with no durable association can never be safely resumed: the
            # approval route would have nothing to revalidate the mission against.
            return False
        proposal = record.proposal
        try:
            link(
                record.action_id, mission.mission_id, proposal.digest,
                now=self.clock(), action_type=proposal.action_type,
                parameters=dict(proposal.parameters), actor_id=mission.actor_id,
                device_id=proposal.device_id or mission.device_id,
                project_id=mission.project_id, resource=proposal.resource,
                service_id=proposal.service_id,
                service_revision=proposal.service_revision,
            )
        except TypeError:
            # A store too old to take the binding cannot enforce it either.
            raise
        except Exception:
            return False
        return True


    @staticmethod
    def _resource_key(mission: Mission, proposal: Proposal) -> str:
        """The stable identity two incompatible operations would contend on.

        The registered service when the repair names one, otherwise a device-scoped
        reference. Never the display name: two projects may each have an "api", and a
        claim on the wrong one would serialise unrelated work.
        """
        service_id = str(getattr(proposal, "service_id", "") or "")
        if service_id:
            return f"server:{service_id}"
        resource = str(getattr(proposal, "resource", "") or "")
        device = str(getattr(mission, "device_id", "") or "")
        return f"resource:{device}:{resource}" if resource else ""

    def _release_resource(self, resource_key: str, holder: str) -> bool:
        release = getattr(self.store, "release_resource", None)
        if not callable(release):
            return True
        try:
            return bool(release(resource_key, holder=holder))
        except Exception:
            # A claim that cannot be released expires on its own; a failed release must
            # not turn a dispatched repair into an error after its effect landed.
            return False

    def _refund_repair(self, mission: Mission) -> None:
        """Give back a reservation that was made but whose dispatch never happened.

        Only ever called when no external effect occurred, so the attempt genuinely was
        not spent. The stored mission is updated inside its transaction, and the caller's
        copy is brought back in step — the same shape the reservation itself uses.
        """
        refund = getattr(self.store, "refund_repair", None)
        if callable(refund):
            with contextlib.suppress(Exception):
                refund(mission.mission_id, now=self.clock())
        mission.repairs = max(0, mission.repairs - 1)

    async def attempt(self, mission: Mission, proposal: Proposal) -> RecoveryAttempt:
        """Propose, authorize, re-observe, dispatch, re-observe, and record what happened."""
        record = RecoveryAttempt(attempt_id=f"rec_{uuid.uuid4().hex[:10]}", proposal=proposal)
        now = self.clock()
        record.before = {"verdict": mission.verdict.value, "at": mission.verdict_at}

        # 1. Authority, before anything is reserved or spent.
        decision = self.authorize(mission, proposal)
        if not getattr(decision, "allowed", False):
            record.state = RecoveryState.CANCELLED
            record.detail = getattr(decision, "reason", "authorization was refused")
            return record

        # 2. Something this resource needs may be down too. Restarting it would not help,
        # and the attempt would be spent for nothing, so it is not dispatched — but the
        # observation that established the dependency is the reason, recorded on the
        # attempt rather than left to be guessed at later.
        blocked = self._blocked_by_dependency(mission)
        if blocked is not None:
            record.state = RecoveryState.ESCALATED
            record.detail = (
                f"{blocked.get('name') or blocked.get('service_id')!r} is a declared "
                "dependency and is not running, so repairing this resource would not help"
            )
            return record

        # 3. A fresh look before dispatching. A service that recovered while the
        # approval was pending must not be restarted.
        current = await _observe(self.observer, mission)
        if current.verdict is Verdict.MET:
            record.state = RecoveryState.CANCELLED
            record.detail = "the condition held when the repair was about to run, so it was not run"
            record.after = current.as_dict()
            return record

        # 3. Spend the attempt atomically. A second worker cannot spend it too.
        detail_method = getattr(self.store, "reserve_repair_detail", None)
        if callable(detail_method):
            reserved, why = detail_method(mission.mission_id, now=now)
        else:
            reserved, why = self.store.reserve_repair(mission.mission_id, now=now), ""
        if not reserved:
            record.state = RecoveryState.ESCALATED
            record.detail = why or "no repair attempt remained"
            return record
        # `reserve_repair` increments the *stored* mission inside its transaction. This
        # object is a separate copy, so without this line the caller's later save would
        # write the pre-increment count back and silently refund the attempt — a broken
        # service could then be repaired forever.
        mission.repairs += 1

        record.state = RecoveryState.RESERVED
        record.updated_at = now
        # From here on the attempt is durable. A crash between here and verification
        # leaves "reserved"/"dispatching" on disk, which is what tells the next process
        # an effect may have happened and must not be replayed.
        self._persist(record)

        # 4. Dispatch through the caller's executor, recording the id before awaiting so
        # a crash leaves a durable reference rather than a mystery.
        record.state = RecoveryState.DISPATCHING
        record.updated_at = self.clock()
        self._persist(record)

        # Coordination: one resource, one consequential operation at a time. A
        # per-mission lease keeps two workers off the same mission, but two *different*
        # missions naming one service can both hold valid, individually-authorized
        # repairs — and a start and a stop are each correct alone and wrong together.
        # The claim is taken here rather than in the executor so every dispatch path
        # (preauthorized, approval-required, retried) goes through it.
        resource_key = self._resource_key(mission, proposal)
        claim_holder = f"{mission.mission_id}/{record.attempt_id}"
        if resource_key:
            claim = getattr(self.store, "claim_resource", None)
            if callable(claim):
                got, why_not = claim(
                    resource_key, holder=claim_holder,
                    operation=proposal.action_type, mission_id=mission.mission_id,
                    now=self.clock(),
                )
                if not got:
                    # Another operation owns the resource. This is not a failed repair —
                    # nothing was dispatched — so the attempt is settled as cancelled and
                    # the reservation is handed back: spending it on a stop that never
                    # ran would bill the mission for another mission's work.
                    record.state = RecoveryState.CANCELLED
                    record.detail = why_not or f"{resource_key} is busy"
                    record.updated_at = self.clock()
                    self._persist(record)
                    self._refund_repair(mission)
                    return record

        # Each dispatch gets its own idempotency key, so a second repair of the same
        # condition is a new operation rather than a replay of the first. The proposal
        # digest stays what an approval is bound to.
        proposal.attempt_key = record.attempt_id
        result = None
        try:
            result = await self.execute(mission, proposal)
            record.execution_id = str(getattr(result, "execution_id", "") or "")
        except Exception as exc:
            record.state = RecoveryState.INTERRUPTED
            record.detail = f"dispatch failed: {type(exc).__name__}"
            record.updated_at = self.clock()
            self._persist(record)
            return record
        finally:
            # The claim covers the dispatch, not the approval wait: a repair parked for
            # a person must not hold the resource for however long the person takes. An
            # approval-resumed effect is governed by the approval boundary instead.
            if resource_key:
                self._release_resource(resource_key, claim_holder)

        # The executor parks an action that policy wants a human to approve. That is
        # not a failure and not a recovery: the execution exists, waits on an action id,
        # and resumes through the ordinary approval route. Recording the ids here is
        # what lets a person approve *this* proposal rather than a lookalike.
        if getattr(result, "awaiting_approval", False):
            record.state = RecoveryState.WAITING_APPROVAL
            record.action_id = str(getattr(result, "action_id", "") or "")
            record.detail = (
                "the repair needs approval; the execution is waiting on action "
                f"{record.action_id}"
            )
            record.updated_at = self.clock()
            # Record which mission this action would act for, and everything else the
            # approval must stay bound to, so the dispatch boundary can revalidate it.
            if not self._link(record, mission):
                record.state = RecoveryState.ESCALATED
                record.detail = "the approval could not be bound to its mission"
                self._persist(record)
                return record
            self._persist(record)
            # The mission may already be waiting on an earlier approval; leaving it
            # there is correct, and forcing the transition would raise.
            with contextlib.suppress(TransitionError):
                transition(mission, Lifecycle.WAITING_APPROVAL, reason=record.detail,
                           now=self.clock())
            return record

        # 5. A fresh observation decides. The execution's own success does not.
        record.state = RecoveryState.VERIFYING
        record.updated_at = self.clock()
        self._persist(record)
        after = await self._verify(mission, record)
        record.after = after.as_dict()
        record_observation(mission, after.verdict, evidence=after.evidence, now=self.clock())
        if after.verdict is Verdict.MET:
            record.state = RecoveryState.RECOVERED
            record.detail = "the condition held after the repair, observed independently"
        elif after.verdict is Verdict.UNKNOWN:
            record.state = RecoveryState.UNKNOWN
            record.detail = after.reason or "the repair ran but could not be verified"
        else:
            record.state = RecoveryState.FAILED
            record.detail = (
                "the repair ran but the condition still does not hold, so it is not recovered"
            )
        record.updated_at = self.clock()
        self._persist(record)
        _reflect(mission, record, now=self.clock())
        # Tell the incident what became of the repair that answered it. Without this the
        # incident records the failure and the diagnosis and then stops — a reader sees a
        # proposal was made but not whether it ran, whether it was approved, or whether
        # the service actually came back. This is the missing half of the lifecycle.
        _record_outcome_on_incident(self.store, record, now=self.clock())
        return record

    async def _verify(self, mission: Mission, record: RecoveryAttempt) -> ObservationResult:
        """Re-observe until the condition holds, the start-up grace expires, or it ends.

        A managed service that was just started is not a service that is already
        healthy: the child is still importing, and checking once would record a
        perfectly good restart as a failed recovery. The wait is bounded by the
        mission's own stored readiness deadline — set when the repair was dispatched —
        so a restart mid-grace continues waiting rather than starting over, and a
        repair on a resource that never becomes healthy still settles.

        A deployment that configures no grace is never made to wait: the stored deadline
        from an earlier configuration cannot outlive the setting that created it.
        """
        after = await _observe(self.observer, mission)
        # UNKNOWN is not settled either. A managed process that was started a moment
        # ago has no verified row yet, so the observation is "not established" rather
        # than "unconfirmed" — and treating those the same meant a live repair from the
        # approval path failed on its first look with no wait at all, while the same
        # repair judged by the coordinator's cycle got its grace.
        if self.readiness_grace_s <= 0 or after.verdict not in {Verdict.VIOLATED,
                                                               Verdict.UNKNOWN}:
            return after
        wait = self.readiness_grace_s
        getter = getattr(self.store, "readiness_remaining", None)
        if callable(getter):
            try:
                remaining = getter(mission.mission_id, now=self.clock())
            except TypeError:
                try:
                    remaining = getter(mission.mission_id)
                except Exception:
                    remaining = None
            except Exception:
                remaining = None
            # A stored *deadline* is authoritative when it is still ahead. Zero means
            # nothing scheduled one — this attempt was dispatched directly, not by a
            # coordinator cycle — so the configured grace applies rather than no wait.
            if remaining is not None and float(remaining) > 0.0:
                wait = min(float(remaining), self.readiness_grace_s)
        # The deadline is the bound. An iteration cap exists only so a clock that never
        # advances cannot spin forever; it is generous enough that the deadline is what
        # normally ends the wait.
        deadline = self.clock() + max(0.0, wait)
        for _ in range(_MAX_READINESS_POLLS):
            if after.verdict is Verdict.MET or self.clock() >= deadline:
                break
            await _sleep(self.readiness_poll_s)
            after = await _observe(self.observer, mission)
        return after


    def attempt_now(self, mission: Mission, proposal: Proposal) -> RecoveryAttempt:
        """Run one attempt from a synchronous caller (the coordinator's cycle).

        The cycle runs in a worker thread, so there is no event loop here to nest
        inside; ``asyncio.run`` is correct. Kept as its own method rather than making
        ``attempt`` synchronous, because a caller already on the loop — an API route —
        can await the async one directly.
        """
        import asyncio

        return asyncio.run(self.attempt(mission, proposal))


async def _sleep(seconds: float) -> None:
    """Wait between readiness observations without blocking the caller's loop."""
    import asyncio

    await asyncio.sleep(max(0.0, float(seconds)))


async def _observe(observer: Observer, mission: Mission) -> ObservationResult:
    """Observe without letting a broken observer change the verdict.

    Mirrors the coordinator's rule: a check that failed says nothing about the
    resource, so an exception becomes ``UNKNOWN`` rather than a violation.
    """
    try:
        result = observer(mission)
        if hasattr(result, "__await__"):
            result = await result
        return result
    except Exception as exc:
        return ObservationResult(
            Verdict.UNKNOWN, reason=f"the observer failed: {type(exc).__name__}"
        )


def _record_outcome_on_incident(store: Any, record: RecoveryAttempt, *, now: float) -> None:
    """Attach the attempt's outcome to the incident its proposal cited.

    Best-effort and never fatal: an incident that cannot be updated must not turn a
    completed repair into an error after its effect landed. The fields written are
    references and settlement facts only — no content, and no new conclusion. A recovery
    that worked does not retroactively prove the diagnosis was right, so the incident's
    `conclusion` is left exactly as the diagnosis produced it.
    """
    incident_id = str(getattr(record.proposal, "incident", "") or "")
    if not incident_id:
        return
    recorder = getattr(store, "record_incident_outcome", None)
    if not callable(recorder):
        return
    with contextlib.suppress(Exception):
        recorder(
            incident_id,
            attempt_id=record.attempt_id,
            state=record.state.value,
            execution_id=record.execution_id,
            action_id=record.action_id,
            detail=record.detail,
            after=record.after,
            now=now,
        )

def _reflect(mission: Mission, record: RecoveryAttempt, *, now: float) -> None:
    """Move the mission to the state its attempt implies.

    A recovered attempt resumes monitoring; anything else keeps the mission in a state
    a person can see and act on. Nothing here schedules another repair — a failure that
    immediately retried would be the unbounded loop this design forbids.
    """
    try:
        if record.state is RecoveryState.RECOVERED:
            transition(mission, Lifecycle.ACTIVE,
                       reason="recovered and observed healthy", now=now)
        elif record.state is RecoveryState.ESCALATED:
            transition(mission, Lifecycle.ESCALATED, reason=record.detail, now=now)
        elif record.state in {RecoveryState.FAILED, RecoveryState.UNKNOWN}:
            transition(mission, Lifecycle.ACTIVE,
                       reason=f"repair attempted and not verified: {record.detail}", now=now)
    except TransitionError:
        # The mission may already be where the attempt implies; leaving it alone is
        # correct, and forcing a state the machine does not allow would be worse.
        return


__all__ = [
    "Proposal",
    "RecoveryAttempt",
    "RecoveryRunner",
    "RecoveryState",
    "proposal_digest",
    "propose",
]
