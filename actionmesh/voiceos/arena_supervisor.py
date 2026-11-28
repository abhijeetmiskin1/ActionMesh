"""AgentArena supervisor — select specialists, run them, and hand work to the pipeline.

This is the runtime half of AgentArena; :mod:`actionmesh.voiceos.arena` is the
arbitration half. A supervisor decides *which* roles a mission needs, runs the ones
that can run now, feeds their claims to arbitration, and — the only part with side
effects — turns the winning proposal into an ordinary session step that the existing
``Orchestrator`` executes.

The constraints that keep this from becoming a second agent framework:

* **Do not add agents a task does not need.** Selection is a pure function of what the
  mission asked for. A request that names no ambiguity and no evidence need activates
  one role, not nine. The default is the smallest set that can answer.
* **A specialist produces claims, not actions.** It is a plain callable taking a
  bounded request and returning :class:`~actionmesh.voiceos.arena.Claim` objects.
  It gets no policy context, no credential, no engine and no ability to run anything.
  Its whole output is text with evidence attached.
* **Execution is the existing pipeline.** The supervisor's only way to act is to add a
  :class:`~actionmesh.voiceos.models.TaskStep` to a session, which then goes through
  registry → policy → approval → executor → verification like any other step. This
  module never calls the executor directly.
* **It is bounded and cancellable.** A run has a deadline and a cancellation flag; a
  cancelled or expired run returns the partial state and says so, rather than
  finishing the work anyway.
"""

from __future__ import annotations

import time
from collections.abc import Callable
from dataclasses import dataclass, field
from enum import StrEnum
from typing import Any

from actionmesh.voiceos.arena import Claim, Proposal, Resolution, Role, arbitrate
from actionmesh.voiceos.mission_budget import MissionBudget


#: What one specialist is. ``answers`` names the situations the role is useful in;
#: selection matches those against what the mission actually contains.
@dataclass(frozen=True)
class Specialist:
    role: Role
    #: Short phrase for a UI. Never used for behaviour.
    purpose: str
    #: The situations this role is worth the cost of running in. A role with an empty
    #: tuple is never selected automatically — it exists to be asked for by name.
    useful_when: tuple[str, ...] = ()
    #: Roles whose output this one needs. Used to order a run, not to gate selection.
    depends_on: tuple[Role, ...] = ()

#: The nine roles, each stating when it earns its cost. Kept as data so selection is
#: inspectable rather than buried in branches.
SPECIALISTS: tuple[Specialist, ...] = (
    Specialist(Role.PLANNER, "turns the request into candidate steps", ("planning",)),
    Specialist(
        Role.EXPLORER, "finds what exists before anything changes",
        ("discovery",), depends_on=(Role.PLANNER,),
    ),
    Specialist(
        Role.DIAGNOSTICIAN, "explains a failure from evidence",
        ("diagnosis",), depends_on=(Role.EXPLORER,),
    ),
    Specialist(
        Role.CRITIC, "argues against a proposal before it runs",
        ("risk", "irreversible"), depends_on=(Role.PLANNER,),
    ),
    Specialist(
        Role.SECURITY, "checks a proposal against the authority boundary",
        ("risk",), depends_on=(Role.PLANNER,),
    ),
    Specialist(
        Role.VERIFIER, "checks whether the goal actually holds",
        ("verification",), depends_on=(Role.PLANNER,),
    ),
    Specialist(Role.RESEARCHER, "gathers outside facts", ("external",)),
    Specialist(
        Role.SYNTHESIZER, "combines several findings into one",
        ("arbitration",), depends_on=(Role.DIAGNOSTICIAN, Role.VERIFIER),
    ),
    Specialist(Role.COORDINATOR, "orders dependent work", ("multi_step",)),
)

#: The situations a selection can turn on. Kept small and explicit so a mission that
#: needs none of them runs one role rather than all nine.
SITUATIONS: tuple[str, ...] = tuple(
    sorted({situation for spec in SPECIALISTS for situation in spec.useful_when})
)


class RunState(StrEnum):
    PENDING = "pending"
    RUNNING = "running"
    DONE = "done"
    FAILED = "failed"
    CANCELLED = "cancelled"
    SKIPPED = "skipped"


@dataclass
class SpecialistRun:
    """The durable state of one specialist in one mission.

    Persisted so a restart can reconcile: a run left ``RUNNING`` when the process died
    is exactly the state that must not be re-run blindly, and a run that was ``SKIPPED``
    because the mission ran an equivalent one must not be re-selected.
    """

    role: Role
    state: RunState = RunState.PENDING
    claims: tuple[Claim, ...] = ()
    notes: tuple[str, ...] = ()
    error: str = ""
    started_at: float | None = None
    finished_at: float | None = None

    @property
    def terminal(self) -> bool:
        return self.state in {RunState.DONE, RunState.FAILED, RunState.CANCELLED,
                              RunState.SKIPPED}

    def as_dict(self) -> dict[str, Any]:
        return {
            "role": self.role.value,
            "state": self.state.value,
            "claims": [claim.as_dict() for claim in self.claims],
            "notes": list(self.notes),
            "error": self.error,
            "started_at": self.started_at,
            "finished_at": self.finished_at,
        }

    @staticmethod
    def from_dict(raw: dict[str, Any]) -> SpecialistRun:
        try:
            role = Role(str(raw.get("role") or ""))
        except ValueError:
            role = Role.COORDINATOR
        try:
            state = RunState(str(raw.get("state") or "pending"))
        except ValueError:
            state = RunState.PENDING
        claims = []
        for item in raw.get("claims") or []:
            if not isinstance(item, dict):
                continue
            try:
                claim_role = Role(str(item.get("role") or role.value))
            except ValueError:
                claim_role = role
            claims.append(
                Claim(
                    role=claim_role,
                    statement=str(item.get("statement") or ""),
                    evidence=tuple(str(ref) for ref in item.get("evidence") or []),
                )
            )
        return SpecialistRun(
            role=role, state=state, claims=tuple(claims),
            notes=tuple(str(note) for note in raw.get("notes") or []),
            error=str(raw.get("error") or ""),
            started_at=raw.get("started_at"),
            finished_at=raw.get("finished_at"),
        )


def select(needs: tuple[str, ...]) -> tuple[Specialist, ...]:
    """The smallest set of roles worth running for ``needs``.

    Selection is deliberately subtractive: with no stated need the answer is one role,
    because a task that asked for nothing specific does not need a panel. Unknown needs
    are ignored rather than treated as "run everything" — a client naming a situation
    this build does not know must not cause a fan-out.

    A role is selected when it is useful for a stated need *or* when a selected role
    depends on it: running the diagnostician without the explorer that gathers what it
    reads would be a role with nothing to look at.
    """
    wanted = set(needs) & set(SITUATIONS)
    chosen = [spec for spec in SPECIALISTS if wanted & set(spec.useful_when)]
    if not chosen and not wanted:
        return (SPECIALISTS[0],)  # the planner alone: the minimum that can propose
    # Pull in dependencies, transitively, so a selected role has its inputs.
    by_role = {spec.role: spec for spec in SPECIALISTS}
    changed = True
    while changed:
        changed = False
        for spec in list(chosen):
            for dependency in spec.depends_on:
                if dependency in by_role and by_role[dependency] not in chosen:
                    chosen.append(by_role[dependency])
                    changed = True
    return tuple(sorted(chosen, key=lambda item: SPECIALISTS.index(item)))


def order(specs: tuple[Specialist, ...]) -> tuple[tuple[Specialist, ...], ...]:
    """Group ``specs`` into dependency layers that can run in parallel.

    Within a layer no specialist depends on another, so they may run concurrently;
    layers must run in order. A dependency cycle cannot occur here — ``SPECIALISTS`` is
    a fixed table — but a missing dependency is simply not in a layer, which is why the
    function returns what it can rather than raising.
    """
    remaining = list(specs)
    placed: dict[Role, int] = {}
    layers: list[list[Specialist]] = []
    for _ in range(len(specs) + 1):
        if not remaining:
            break
        layer = [spec for spec in remaining
                 if all(dep in placed or dep not in {s.role for s in specs}
                        for dep in spec.depends_on)]
        if not layer:
            # A cycle (impossible with the table above) or an unsatisfiable dependency:
            # put the rest in one final layer rather than loop forever.
            layers.append(list(remaining))
            break
        index = len(layers)
        for spec in layer:
            placed[spec.role] = index
        layers.append(layer)
        remaining = [spec for spec in remaining if spec not in layer]
    return tuple(tuple(layer) for layer in layers)


@dataclass
class ArenaRun:
    """One mission's arena state, durable across a restart."""

    mission: str
    needs: tuple[str, ...] = ()
    runs: list[SpecialistRun] = field(default_factory=list)
    resolutions: tuple[Resolution, ...] = ()
    #: Set when the mission was cancelled; a resumed run checks it before each layer.
    cancelled: bool = False
    deadline: float | None = None

    def run_for(self, role: Role) -> SpecialistRun | None:
        return next((item for item in self.runs if item.role is role), None)

    def as_dict(self) -> dict[str, Any]:
        return {
            "mission": self.mission,
            "needs": list(self.needs),
            "runs": [run.as_dict() for run in self.runs],
            "resolutions": [item.as_dict() for item in self.resolutions],
            "cancelled": self.cancelled,
            "deadline": self.deadline,
        }

    @staticmethod
    def from_dict(raw: dict[str, Any]) -> ArenaRun:
        return ArenaRun(
            mission=str(raw.get("mission") or ""),
            needs=tuple(str(item) for item in raw.get("needs") or []),
            runs=[SpecialistRun.from_dict(item) for item in raw.get("runs") or []
                  if isinstance(item, dict)],
            cancelled=raw.get("cancelled") is True,
            deadline=raw.get("deadline"),
        )


def reconcile(run: ArenaRun) -> tuple[str, ...]:
    """What a restart must do about ``run``, stated as notes.

    A specialist left ``RUNNING`` when the process died has an unknown outcome: its
    claims may or may not have been produced. It is marked ``FAILED`` rather than
    re-run, because re-running a specialist that did answer could double evidence and
    make the arena count one finding twice — the exact error arbitration exists to
    prevent. The note says so, so the next reader knows why.
    """
    notes: list[str] = []
    for item in run.runs:
        if item.state is RunState.RUNNING:
            item.state = RunState.FAILED
            item.error = "the process ended while this specialist was running"
            notes.append(f"{item.role.value}: interrupted, not re-run")
        elif item.state is RunState.PENDING and run.cancelled:
            item.state = RunState.CANCELLED
            notes.append(f"{item.role.value}: cancelled before it started")
    return tuple(notes)


#: A specialist's implementation: bounded request in, claims out.
SpecialistFn = Callable[[str], tuple[Claim, ...]]


def run_arena(
    arena: ArenaRun,
    *,
    request: str,
    specialists: dict[Role, SpecialistFn],
    budget: MissionBudget | None = None,
    now: Callable[[], float] = time.monotonic,
) -> ArenaRun:
    """Run the selected specialists in dependency order and arbitrate their claims.

    Each layer runs before the next, since a role's claims can depend on an earlier
    one's. Within a layer the calls are independent, but this function runs them in
    order: the specialists here are deterministic and cheap, and introducing threads
    would buy latency the caller does not need while making failure handling harder
    to reason about. The layer structure is what matters — it is what a caller with
    genuinely parallel specialists would fan out over.

    A specialist that raises is marked ``FAILED`` with its own error and the run
    continues: one broken voice must not silence the rest, and arbitration already
    handles a missing claim honestly (it simply is not evidence).

    Every specialist call is charged to ``budget`` when one is supplied, so an arena
    cannot spend past the mission it belongs to.
    """
    if arena.cancelled:
        for item in arena.runs:
            if not item.terminal:
                item.state = RunState.CANCELLED
        return arena
    specs = tuple(
        spec for spec in SPECIALISTS if arena.run_for(spec.role) is not None
    )
    for layer in order(specs):
        for spec in layer:
            if arena.cancelled:
                state = arena.run_for(spec.role)
                if state is not None and not state.terminal:
                    state.state = RunState.CANCELLED
                continue
            if arena.deadline is not None and now() >= arena.deadline:
                state = arena.run_for(spec.role)
                if state is not None and not state.terminal:
                    state.state = RunState.CANCELLED
                    state.error = "the arena deadline passed"
                continue
            state = arena.run_for(spec.role)
            if state is None or state.terminal:
                continue
            if budget is not None:
                reservation = budget.reserve()
                if reservation is None:
                    state.state = RunState.SKIPPED
                    state.error = budget.exhausted() or "the mission budget is spent"
                    continue
            else:
                reservation = None
            implementation = specialists.get(spec.role)
            if implementation is None:
                state.state = RunState.SKIPPED
                state.error = "no implementation is wired for this role in this build"
                if reservation is not None:
                    reservation.release()
                continue
            state.state = RunState.RUNNING
            state.started_at = now()
            try:
                claims = implementation(request)
            except Exception as exc:  # a specialist must not take the mission down
                state.state = RunState.FAILED
                state.error = f"{type(exc).__name__}: {exc}"[:200]
                state.finished_at = now()
                if reservation is not None:
                    reservation.commit(failed=True)
                continue
            state.claims = tuple(claims)
            state.state = RunState.DONE
            state.finished_at = now()
            if reservation is not None:
                reservation.commit()
    proposals = tuple(
        Proposal(role=item.role, claims=item.claims, notes=item.notes)
        for item in arena.runs
        if item.state is RunState.DONE
    )
    arena.resolutions = arbitrate(proposals)
    return arena


__all__ = [
    "SITUATIONS",
    "SPECIALISTS",
    "ArenaRun",
    "RunState",
    "Specialist",
    "SpecialistFn",
    "SpecialistRun",
    "order",
    "reconcile",
    "run_arena",
    "select",
]
