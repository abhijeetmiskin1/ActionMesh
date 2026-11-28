"""Task sessions: what was asked, what was proposed, what actually happened.

A session is **interaction state, never authority**. It deliberately has no field for
permissions, grants, risk levels or an approval decision — those live in the consent
store, the registry and the policy engine, and a conversation that could describe its
own authority would be the second policy engine this product refuses to have.

Steps are recorded one at a time because that is how they run: each step is its own
ActionMesh execution, with its own authorization, its own approval if the risk asks for
one, and its own verification. A session that "just worked" without any of that is a
bug, not a feature.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from datetime import UTC, datetime
from typing import Any

#: What a step can be doing. `awaiting_approval` is a step whose execution parked;
#: it is not finished, and nothing may report it as one.
STEP_STATES = (
    "pending",
    "running",
    "awaiting_approval",
    # C35: the process that owned the run is gone and its outcome is unknown.
    "interrupted",
    "succeeded",
    "succeeded_unverified",
    "failed",
    "denied",
    "cancelled",
    "skipped",
)

#: What a session can be doing.
SESSION_STATES = (
    "proposed",
    "running",
    "awaiting_approval",
    "needs_review",
    "interrupted",
    "completed",
    "stopped",
    "failed",
    "cancelled",
)


def _now() -> str:
    return datetime.now(UTC).isoformat()


@dataclass
class TaskStep:
    """One proposed action, plus the evidence of whatever actually happened to it."""

    index: int
    label: str
    action_type: str
    parameters: dict[str, Any] = field(default_factory=dict)
    #: Optional stable identity for a retryable typed action; never authority.
    idempotency_key: str = ""
    #: A condition on an earlier step's observed result, e.g. ``{"step": 0, "exit_code": 0}``.
    #: Operator-authored, never model-authored.
    when: dict[str, Any] = field(default_factory=dict)
    state: str = "pending"
    execution_id: str = ""
    verified: bool | None = None
    observed: dict[str, Any] = field(default_factory=dict)
    error: str = ""
    #: C36 — the computer this step is addressed to, resolved when the plan was made.
    #: Empty means "whatever the session's target is", which is how a continuation
    #: follows the conversation's current selection rather than repeating an old one.
    #: This is a *routing request*: the executor re-resolves it and refuses a device
    #: that is unknown, offline, revoked or out of role. A step cannot widen authority
    #: by naming a machine; it can only aim at one.
    device_id: str = ""
    #: A parameter whose value is an id an *earlier step observed*, e.g.
    #: ``{"process_id": {"from_step": 0, "key": "servers"}}``. Set only by this package's
    #: own decompositions, never by a model or a template author: the shape is narrow
    #: (an index, a key and one field) so it cannot be used to compute a value. Without
    #: it, a plan like "check the server, then read its logs" has no honest way to name
    #: the process, and the alternative — inventing an id — is exactly the guess this
    #: product refuses. The resolved value is copied into ``parameters`` when the step
    #: runs, so the orchestrator and the graph see an ordinary concrete parameter.
    bind: dict[str, Any] = field(default_factory=dict)
    #: Read-only views of what earlier steps observed, stamped when the session is made.
    #: A client never sees these: ``to_dict`` does not include them. They exist so the
    #: diagnosis route can read one process's log without the log ever being persisted.
    analysis: dict[str, Any] = field(default_factory=dict)

    @property
    def settled(self) -> bool:
        return self.state in {
            "succeeded",
            "succeeded_unverified",
            "failed",
            "denied",
            "cancelled",
            "skipped",
            "interrupted",
        }

    def to_dict(self) -> dict[str, Any]:
        """The client's view of a step.

        ``bind`` and ``analysis`` are deliberately absent. ``bind`` describes how the
        orchestrator will fill a parameter and is not something a client reads or
        writes; ``analysis`` holds the question a diagnosis step was created to answer
        and, after the fact, the sentence that answer was recorded as — neither is
        part of the step's capability.

        This is *not* the storage format. :meth:`to_storage` is, because a persisted
        session has to come back as the same plan: dropping ``bind`` would turn "read
        the log of the server you just found" into "read the log of nothing", and
        dropping ``analysis`` would turn an explanation placeholder into a step some
        later run would try to dispatch.
        """
        return {
            "index": self.index,
            "label": self.label,
            "action_type": self.action_type,
            "parameters": dict(self.parameters),
            "idempotency_key": self.idempotency_key,
            "when": dict(self.when),
            "state": self.state,
            "execution_id": self.execution_id,
            "verified": self.verified,
            "observed": dict(self.observed),
            "error": self.error,
            "device_id": self.device_id,
        }

    def to_storage(self) -> dict[str, Any]:
        """Everything needed to restore this step *as the same plan*, for the store.

        Adds the two fields the client view omits. ``analysis`` never holds a log: it
        holds the question, the computer it was asked about and the sentence the
        explanation was recorded as, all of which the user has already been shown.
        """
        out = self.to_dict()
        out["bind"] = {name: dict(spec) if isinstance(spec, dict) else spec
                       for name, spec in self.bind.items()}
        out["analysis"] = dict(self.analysis)
        return out

    @staticmethod
    def from_dict(raw: dict[str, Any]) -> TaskStep:
        return TaskStep(
            index=int(raw.get("index", 0)),
            label=str(raw.get("label", "")),
            action_type=str(raw.get("action_type", "")),
            parameters=dict(raw.get("parameters") or {}),
            idempotency_key=str(raw.get("idempotency_key") or ""),
            when=dict(raw.get("when") or {}),
            state=str(raw.get("state") or "pending"),
            execution_id=str(raw.get("execution_id") or ""),
            verified=raw.get("verified"),
            observed=dict(raw.get("observed") or {}),
            error=str(raw.get("error") or ""),
            device_id=str(raw.get("device_id") or ""),
            bind=dict(raw.get("bind") or {}),
            analysis=dict(raw.get("analysis") or {}),
        )


@dataclass
class GoalBinding:
    """What a session is *for*, kept beside the steps that try to achieve it.

    IC-3. A plan says which actions to take. It does not say what the user wanted,
    how anyone would know it worked, or what must remain true while it runs — so
    "every step returned 200" was the only notion of done, and that is a statement
    about execution, not about the goal.

    This binds those facts to the session so they persist with it: the intent as it
    was compiled, the observation that would confirm success, the constraints that
    are *not* to be violated, and the mission budget the work spends from. It is a
    record, not an authority: it cannot permit an action, and nothing reads it to
    decide whether one may run. Its only job is to make "did this succeed" a question
    about the goal rather than about the transport.

    ``satisfied`` starts ``None`` — unanswered — and stays ``None`` until an
    observation of the *goal's own condition* says otherwise. A step succeeding never
    sets it; that upgrade has to be earned by :mod:`actionmesh.core.verification`.
    """

    intent: str = ""
    #: ``GoalState`` from the compiler, as a plain string so the record survives a
    #: format change without failing to load.
    state: str = ""
    #: ``success[].kind`` values the compiler produced, each naming an observation the
    #: verification layer knows how to make.
    success: tuple[dict[str, Any], ...] = ()
    #: Statements the goal must not violate, e.g. "do not stop the production server".
    #: Held for reporting and for the verifier to check; never a permission.
    constraints: tuple[str, ...] = ()
    project_id: str = ""
    device_id: str = ""
    #: ``None`` until observed. ``True``/``False`` must come from checking the
    #: condition, never from a step's state.
    satisfied: bool | None = None
    #: Why the current answer is what it is, in the words of whoever observed it.
    evidence: str = ""

    @property
    def answered(self) -> bool:
        return self.satisfied is not None

    def as_dict(self) -> dict[str, Any]:
        return {
            "intent": self.intent,
            "state": self.state,
            "success": [dict(item) for item in self.success],
            "constraints": list(self.constraints),
            "project_id": self.project_id,
            "device_id": self.device_id,
            "satisfied": self.satisfied,
            "evidence": self.evidence,
        }

    @staticmethod
    def from_dict(raw: dict[str, Any]) -> GoalBinding:
        return GoalBinding(
            intent=str(raw.get("intent") or ""),
            state=str(raw.get("state") or ""),
            success=tuple(
                dict(item) for item in raw.get("success") or [] if isinstance(item, dict)
            ),
            constraints=tuple(str(item) for item in raw.get("constraints") or []),
            project_id=str(raw.get("project_id") or ""),
            device_id=str(raw.get("device_id") or ""),
            satisfied=raw.get("satisfied") if isinstance(raw.get("satisfied"), bool) else None,
            evidence=str(raw.get("evidence") or ""),
        )


@dataclass
class TaskSession:
    """A request, the steps proposed for it, and who asked."""

    session_id: str
    actor_id: str
    request: str
    steps: list[TaskStep] = field(default_factory=list)
    device_id: str = ""
    status: str = "proposed"
    automatic: bool = False
    run_policy: dict[str, Any] | None = field(default=None, repr=False)
    summary: str = ""
    created_at: str = field(default_factory=_now)
    updated_at: str = field(default_factory=_now)
    #: IC-3 — what this session is trying to achieve, bound at compile time. ``None``
    #: for a session built by a path that never compiled a goal (a template, a
    #: continuation), which is honest: those sessions have steps but no stated goal.
    goal: GoalBinding | None = None
    #: IC-4 — how many times this session's remaining plan has actually been revised
    #: in response to an observation, and why. Both persist so the bound survives a
    #: restart and a reader can see the plan was adjusted rather than wonder why a
    #: step was skipped.
    replans_spent: int = 0
    replan_notes: list[str] = field(default_factory=list)

    def touch(self) -> None:
        self.updated_at = _now()

    def pending_step(self) -> TaskStep | None:
        """The next step that may be attempted, or ``None`` when the work is done.

        An ``analysis`` step is never returned: it is a place for an explanation the
        diagnose route fills in, not a capability, and it carries no action type. The
        skip lives here rather than at each call site so no future dispatcher can look
        at the plan, see an unsettled step and try to run it.
        """
        for step in self.steps:
            if step.analysis:
                continue
            if not step.settled:
                return step
        return None

    def step(self, index: int) -> TaskStep | None:
        for item in self.steps:
            if item.index == index:
                return item
        return None

    def to_dict(self) -> dict[str, Any]:
        return {
            "session_id": self.session_id,
            "actor_id": self.actor_id,
            "request": self.request,
            "device_id": self.device_id,
            "status": self.status,
            "summary": self.summary,
            "created_at": self.created_at,
            "updated_at": self.updated_at,
            "steps": [step.to_dict() for step in self.steps],
            # The bound goal is a fact about the *request*, not about any one step, so
            # a client reading the session sees what it was for. `None` when the
            # session has no compiled goal.
            "goal": self.goal.as_dict() if self.goal is not None else None,
            # How much of the bounded replanning allowance was spent, and on what.
            # Present even when zero so a client can show the bound rather than infer it.
            "replans_spent": self.replans_spent,
            "replan_notes": list(self.replan_notes),
        }

    def to_storage(self) -> dict[str, Any]:
        """The store's view: the client view plus everything restoration needs.

        Kept as its own method so the difference between "what a client may see" and
        "what makes the plan runnable again" is a named thing rather than an omission
        somebody has to notice. A session written with :meth:`to_dict` still loads --
        it just comes back without its binds, which is why only the store calls this.
        """
        out = self.to_dict()
        out["automatic"] = self.automatic
        out["run_policy"] = self.run_policy
        out["steps"] = [step.to_storage() for step in self.steps]
        return out

    @staticmethod
    def from_dict(raw: dict[str, Any]) -> TaskSession:
        goal_raw = raw.get("goal")
        return TaskSession(
            session_id=str(raw.get("session_id", "")),
            actor_id=str(raw.get("actor_id", "")),
            request=str(raw.get("request", "")),
            device_id=str(raw.get("device_id") or ""),
            status=str(raw.get("status") or "proposed"),
            automatic=raw.get("automatic") is True,
            run_policy=raw.get("run_policy") if isinstance(raw.get("run_policy"), dict) else None,
            summary=str(raw.get("summary") or ""),
            created_at=str(raw.get("created_at") or _now()),
            updated_at=str(raw.get("updated_at") or _now()),
            steps=[TaskStep.from_dict(item) for item in raw.get("steps") or []],
            goal=GoalBinding.from_dict(goal_raw) if isinstance(goal_raw, dict) else None,
            replans_spent=int(raw.get("replans_spent") or 0),
            replan_notes=[str(item) for item in raw.get("replan_notes") or []],
        )


@dataclass
class Conversation:
    """Per-actor conversational context. Separate from credentials on purpose.

    ``references`` holds what the last observation actually listed — process ids,
    server names — so "stop the second one" can resolve to a target the user was shown.
    It is a memory of *labels*, never a grant: the resolved action still goes through
    policy, consent and approval like any other.
    """

    actor_id: str
    history: list[dict[str, str]] = field(default_factory=list)
    active_session_id: str = ""
    device_id: str = ""
    awaiting_deal_product: bool = False
    awaiting_github_repository: bool = False
    #: A goal whose compilation stopped for missing facts, and the question that was
    #: asked. Held as a whole goal rather than a boolean because the answer fills in
    #: *one* fact: without the original request and the rest of the facts there would
    #: be nothing to resume, and the user would have to repeat the command. Never
    #: authority — the recompiled proposal still goes through policy like any other.
    pending_goal: dict[str, str] | None = None
    references: list[dict[str, str]] = field(default_factory=list)
    updated_at: str = field(default_factory=_now)
    #: The session ``active_session_id`` names, resolved by whoever loaded it. Derived,
    #: never stored: a conversation that carried its own copy of a task could drift from
    #: the record the executor actually wrote.
    active_session: TaskSession | None = field(default=None, repr=False, compare=False)

    def remember(self, role: str, text: str, limit: int = 40) -> None:
        self.history.append({"role": role, "text": text, "at": _now()})
        del self.history[:-limit]

    def reference(self, ordinal: int) -> dict[str, str] | None:
        """One-based ordinal into the last observed inventory."""
        if 1 <= ordinal <= len(self.references):
            return self.references[ordinal - 1]
        return None

    def to_dict(self) -> dict[str, Any]:
        return {
            "actor_id": self.actor_id,
            "history": list(self.history),
            "active_session_id": self.active_session_id,
            "device_id": self.device_id,
            "awaiting_deal_product": self.awaiting_deal_product,
            "awaiting_github_repository": self.awaiting_github_repository,
            # A question survives a restart: a user who answers a prompt after the
            # service was restarted should not have to repeat the original command.
            "pending_goal": self.pending_goal,
            "references": list(self.references),
            "updated_at": self.updated_at,
        }

    @staticmethod
    def from_dict(raw: dict[str, Any]) -> Conversation:
        return Conversation(
            actor_id=str(raw.get("actor_id", "")),
            history=[dict(item) for item in raw.get("history") or []],
            active_session_id=str(raw.get("active_session_id") or ""),
            device_id=str(raw.get("device_id") or ""),
            awaiting_deal_product=raw.get("awaiting_deal_product") is True,
            awaiting_github_repository=raw.get("awaiting_github_repository") is True,
            pending_goal=(
                {str(k): str(v) for k, v in raw["pending_goal"].items()}
                if isinstance(raw.get("pending_goal"), dict)
                else None
            ),
            references=[dict(item) for item in raw.get("references") or []],
            updated_at=str(raw.get("updated_at") or _now()),
        )


__all__ = ["SESSION_STATES", "STEP_STATES", "Conversation", "TaskSession", "TaskStep"]
