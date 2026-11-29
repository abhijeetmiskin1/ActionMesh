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
        continuum: Any = None,
        policy: Any = None,
    ) -> None:
        self.engine = engine
        self.registry = registry
        self.consent_store = consent_store
        self.actor_id = actor_id
        #: An explicit policy wins; otherwise the continuum's own is used, because that
        #: is what the executor will evaluate at dispatch. A pre-check against a
        #: different policy would authorise things the run then refuses.
        self.policy = policy
        self._continuum = continuum

    def grants_now(self) -> list[Any]:
        """The actor's grants *now*, read from the store rather than remembered.

        A consent withdrawn between the repair being parked and a person approving it
        has to stop the effect. The context captured when the action parked carries the
        grants it was built with, so re-authorising from that context would re-affirm a
        permission the actor no longer has — found live: revoking device.server.control
        after approval still started the service.
        """
        getter = getattr(self.consent_store, "grants_for", None)
        if not callable(getter):
            return []
        try:
            return list(getter(self.actor_id))
        except Exception:
            # A store that cannot answer means no grant can be confirmed, which fails
            # closed — the same rule the engine applies when it cannot read one.
            return []

    def dispatch_policy(self) -> Any:
        if self.policy is not None:
            return self.policy
        if self._continuum is None:
            return None
        try:
            return self._continuum.context().policy
        except Exception:
            return None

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
        # The policy this deployment actually dispatches under. A pre-check that used
        # a different policy than the executor would authorise things the run then
        # refuses — or, worse, refuse things the run would allow.
        context = build_context(
            action, definition, actor, grants=grants, policy=self.dispatch_policy()
        )
        outcome = self.engine.evaluate(context)
        # `PolicyOutcome` has no `allowed` flag: a decision can be ALLOW *and* still
        # require approval, so the engine exposes one method that answers the question
        # the caller actually has. Reading a nonexistent attribute would have made every
        # proposal look denied while the reason said "policy allowed".
        if outcome.authorizes_execution():
            return _Decision(True, "")
        if outcome.requires_approval:
            # Approval-required is NOT a refusal: the executor's own dispatch will park
            # the action and mint the action id a human approves. Vetoing it here would
            # mean no execution is ever created to wait on, so an APPROVAL_REQUIRED
            # policy could never actually reach a person.
            return _Decision(True, "")
        reasons = "; ".join(str(item) for item in outcome.reasons or ())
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
            # The *attempt's* id, not the proposal's digest. A digest is a function of
            # the action and its arguments, so every repair of one condition produces
            # the same one — and the executor's ledger replays a completed key as a
            # cached success. A second repair of the same broken service therefore
            # "succeeded" in two milliseconds, returning the first run's result, without
            # starting anything: the service stayed down and the mission recorded a
            # repair that never happened. The digest still binds the proposal to its
            # approval; it is simply not an identity for this dispatch.
            idempotency_key=proposal.attempt_key or proposal.digest,
        )
        # An action parked for approval is reported as such, with the action id an
        # approval has to name. Without these the caller cannot tell "waiting for a
        # person" from "finished", and would record a recovery that never ran.
        action_id = ""
        if step.state == "awaiting_approval" and step.execution_id:
            action_id = self._waiting_action_id(step.execution_id)
        return _ExecutionResult(
            execution_id=step.execution_id,
            state=step.state,
            verified=step.verified,
            error=step.error,
            awaiting_approval=step.state == "awaiting_approval",
            action_id=action_id,
        )

    @staticmethod
    def resource_key(mission: Any, proposal: Any) -> str:
        """The stable identity two incompatible operations would contend on.

        The registered service when the repair names one, otherwise a device-scoped
        reference for the resource. Never the display name: two projects may each have
        an "api", and a claim on the wrong one would serialise unrelated work.
        """
        service_id = str(getattr(proposal, "service_id", "") or "")
        if service_id:
            return f"server:{service_id}"
        resource = str(getattr(proposal, "resource", "") or "")
        device = str(getattr(mission, "device_id", "") or "")
        return f"resource:{device}:{resource}" if resource else ""

    def _waiting_action_id(self, execution_id: str) -> str:
        """The action id the engine is waiting on, read back from its own report."""
        engine = getattr(self.continuum.orchestrator, "engine", None)
        if engine is None:
            return ""
        for entry in engine.awaiting_approval():
            if entry.get("execution_id") != execution_id:
                continue
            actions = entry.get("actions") or []
            if actions:
                return str(actions[0].get("action_id") or "")
        return ""


class _ExecutionResult:
    """What a dispatch produced, in the fields the recovery module records."""

    __slots__ = ("action_id", "awaiting_approval", "error", "execution_id", "state", "verified")

    def __init__(
        self,
        execution_id: str,
        state: str,
        verified: bool | None,
        error: str,
        *,
        awaiting_approval: bool = False,
        action_id: str = "",
    ) -> None:
        self.execution_id = execution_id
        self.state = state
        self.verified = verified
        self.error = error
        self.awaiting_approval = awaiting_approval
        self.action_id = action_id


__all__ = ["ContinuumExecutor", "PolicyAuthorizer"]
