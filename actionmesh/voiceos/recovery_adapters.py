"""Production adapters that bind recovery to the real ActionMesh pipeline.

:mod:`actionmesh.voiceos.recovery` is written against three injected functions —
``authorize``, ``execute`` and a target resolver — so its ordering can be tested
without an engine. This module supplies the real ones.

Two rules decide the shape:

* **Authorization is asked of the policy engine, not decided here.** The adapter builds
  the same ``PolicyContext`` the executor would build for this actor and asks
  ``PolicyEngine.evaluate``. It is a *pre-check* — the engine evaluates again when the
  action actually runs — and it exists so a mission does not dispatch something policy
  will refuse, and so the refusal reason can be recorded on the mission.
* **Dispatch is the continuum runner.** ``execute`` calls ``run_action``, which is the
  path the plain GoalContract monitor already uses: policy, executor, independent
  verifier, audit. There is no second execution route, and a recovery cannot do
  anything an ordinary action could not.

Neither adapter can widen authority. A recovery acts as the mission's actor with the
consents that actor actually holds.
"""

from __future__ import annotations

from typing import Any

from actionmesh.core.permissions.context import build_context
from actionmesh.protocol.models import Action, ActionTarget


class PolicyAuthorizer:
    """Whether the mission's actor may perform this proposal, asked of the policy engine."""

    def __init__(
        self,
        *,
        engine: Any,
        registry: Any,
        consent_store: Any,
        actor_id: str,
        policy: Any = None,
    ) -> None:
        self.engine = engine
        self.registry = registry
        self.consent_store = consent_store
        self.actor_id = actor_id
        self.policy = policy

    def __call__(self, mission: Any, proposal: Any) -> Any:
        """Evaluate the proposal's action as the mission's actor.

        Returns a small object with ``allowed`` and ``reason`` so the recovery module
        does not depend on the policy engine's own result type.
        """
        from actionmesh.protocol.models import Identity

        definition = None
        try:
            definition = self.registry.get(proposal.action_type)
        except Exception:
            definition = None
        if definition is None:
            return _Decision(False, f"{proposal.action_type!r} is not registered")
        # `Action` carries no principal: the actor is part of the *context*, which is
        # what makes "who asked" a property of the decision rather than of the action
        # object someone could construct.
        action = Action(
            type=proposal.action_type,
            parameters=dict(proposal.parameters),
            target=ActionTarget(type="device", id=mission.device_id) if mission.device_id else None,
            risk_level=definition.risk_level,
        )
        actor = Identity(id=self.actor_id, kind="user", display="")
        grants = self.consent_store.grants_for(self.actor_id)
        context = build_context(
            action, definition, actor, grants=grants, policy=self.policy
        )
        outcome = self.engine.evaluate(context)
        # `PolicyOutcome` has no `allowed` flag: a decision can be ALLOW *and* still
        # require approval, so the engine exposes one method that answers the question
        # the caller actually has. Reading a nonexistent attribute would have made every
        # proposal look denied while the reason said "policy allowed".
        if outcome.authorizes_execution():
            return _Decision(True, "")
        reasons = "; ".join(str(item) for item in outcome.reasons or ())
        if outcome.requires_approval:
            return _Decision(False, reasons or "the repair needs approval before it can run")
        return _Decision(False, reasons or "policy denied the repair")


class _Decision:
    """The shape the recovery module reads: ``allowed`` and ``reason``."""

    __slots__ = ("allowed", "reason")

    def __init__(self, allowed: bool, reason: str) -> None:
        self.allowed = allowed
        self.reason = reason


class ContinuumExecutor:
    """Dispatches a proposal through the continuum runner — the one execution path.

    ``run_action`` is the same call the plain GoalContract monitor makes for its own
    repairs, so a mission's recovery goes through the identical policy check, executor,
    lease and independent verifier. The idempotency key is the proposal digest, so a
    retried dispatch of the *same* approved proposal is recognisable as the same
    operation rather than a new one.
    """

    def __init__(self, *, continuum: Any, device_id: str = "") -> None:
        self.continuum = continuum
        self.device_id = device_id

    async def __call__(self, mission: Any, proposal: Any) -> Any:
        from actionmesh.voiceos.continuum import GoalContract, GoalState

        probe = GoalState(
            contract=GoalContract(description=f"Recover {proposal.resource}"),
            device_id=mission.device_id or self.device_id,
        )
        step = await self.continuum.run_action(
            probe,
            proposal.action_type,
            dict(proposal.parameters),
            idempotency_key=proposal.digest,
        )
        return _ExecutionResult(
            execution_id=step.execution_id,
            state=step.state,
            verified=step.verified,
            error=step.error,
        )


class _ExecutionResult:
    """What a dispatch produced, in the fields the recovery module records."""

    __slots__ = ("error", "execution_id", "state", "verified")

    def __init__(self, execution_id: str, state: str, verified: bool | None, error: str) -> None:
        self.execution_id = execution_id
        self.state = state
        self.verified = verified
        self.error = error


__all__ = ["ContinuumExecutor", "PolicyAuthorizer"]
