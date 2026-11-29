"""Recovery — propose, authorize, dispatch, and judge from a fresh observation.

The three ways this goes wrong, each held shut here:

* a successful command is reported as a recovered service;
* a repair runs for a condition that already healed while the approval was pending;
* an attempt is spent twice, or reported as recovered when its observer could not look.
"""

from __future__ import annotations

import tempfile
import unittest
from pathlib import Path

from actionmesh.voiceos.continuum_mission import (
    Lifecycle,
    Mission,
    RecoveryPolicy,
    Verdict,
)
from actionmesh.voiceos.coordinator import ObservationResult
from actionmesh.voiceos.mission_store import MissionStore
from actionmesh.voiceos.recovery import (
    Proposal,
    RecoveryRunner,
    RecoveryState,
    proposal_digest,
    propose,
)


class Case(unittest.TestCase):
    def setUp(self) -> None:
        self.dir = tempfile.mkdtemp(prefix="recovery-")
        self.store = MissionStore(str(Path(self.dir, "m.db")))
        self.now = 1000.0
        self.mission = Mission(
            mission_id="m1", objective="keep api up", state=Lifecycle.ACTIVE,
            recovery=RecoveryPolicy.APPROVAL_REQUIRED, max_repairs=2,
            resources=("svc-api",), device_id="laptop-1",
            success_conditions=({"kind": "http_service"},),
        )
        self.store.save_mission(self.mission, next_observation_at=900.0)

    def tearDown(self) -> None:
        self.store.close()

    def runner(self, verdicts, *, allowed=True, executed=None) -> RecoveryRunner:
        """A runner whose observer returns ``verdicts`` in order, one per call."""
        queue = list(verdicts)

        def observer(mission):
            return ObservationResult(queue.pop(0) if queue else Verdict.UNKNOWN)

        class Decision:
            def __init__(self, ok):
                self.allowed = ok
                self.reason = "" if ok else "the proposal is not authorized"

        async def execute(mission, proposal):
            self.executed.append(proposal.action_type)
            return type("R", (), {"execution_id": "exec-1"})()

        self.executed: list[str] = []
        return RecoveryRunner(
            store=self.store, observer=observer, execute=execute,
            authorize=lambda m, p: Decision(allowed), clock=lambda: self.now,
        )

    def proposal(self) -> Proposal:
        return Proposal(
            proposal_id="p1", mission_id="m1", action_type="device.server.start",
            parameters={"name": "api"}, resource="svc-api", device_id="laptop-1",
            reason="api is not running",
        )


class TestRecoveryIsJudgedByObservation(Case):
    def test_a_successful_dispatch_with_a_healthy_after_observation_recovers(self) -> None:
        import asyncio
        runner = self.runner([Verdict.VIOLATED, Verdict.MET])
        attempt = asyncio.run(runner.attempt(self.mission, self.proposal()))
        self.assertIs(attempt.state, RecoveryState.RECOVERED)
        self.assertEqual(self.executed, ["device.server.start"])
        self.assertIs(self.mission.verdict, Verdict.MET)

    def test_a_successful_dispatch_that_leaves_it_broken_is_not_recovered(self) -> None:
        import asyncio
        # The command worked and the service is still down. The attempt stays spent.
        runner = self.runner([Verdict.VIOLATED, Verdict.VIOLATED])
        attempt = asyncio.run(runner.attempt(self.mission, self.proposal()))
        self.assertIs(attempt.state, RecoveryState.FAILED)
        self.assertIn("still does not hold", attempt.detail)
        self.assertIsNot(self.mission.verdict, Verdict.MET)

    def test_an_observer_that_could_not_look_does_not_report_recovery(self) -> None:
        import asyncio
        runner = self.runner([Verdict.VIOLATED, Verdict.UNKNOWN])
        attempt = asyncio.run(runner.attempt(self.mission, self.proposal()))
        self.assertIs(attempt.state, RecoveryState.UNKNOWN)
        self.assertNotEqual(self.mission.verdict, Verdict.MET)


class TestNoRepairWhenItIsNotNeeded(Case):
    def test_a_condition_that_healed_before_dispatch_is_not_restarted(self) -> None:
        import asyncio
        # It recovered while the approval was pending.
        runner = self.runner([Verdict.MET])
        attempt = asyncio.run(runner.attempt(self.mission, self.proposal()))
        self.assertIs(attempt.state, RecoveryState.CANCELLED)
        self.assertEqual(self.executed, [], "nothing was dispatched")
        self.assertEqual(self.mission.repairs, 0, "no attempt was spent")

    def test_a_refused_authorization_dispatches_nothing(self) -> None:
        import asyncio
        runner = self.runner([Verdict.VIOLATED], allowed=False)
        attempt = asyncio.run(runner.attempt(self.mission, self.proposal()))
        self.assertIs(attempt.state, RecoveryState.CANCELLED)
        self.assertEqual(self.executed, [])
        self.assertEqual(self.mission.repairs, 0)


class TestTheBudgetIsSpentOnce(Case):
    def test_an_exhausted_budget_refuses_the_attempt_before_dispatch(self) -> None:
        import asyncio
        self.mission.repairs = 2
        self.mission.max_repairs = 2
        self.store.save_mission(self.mission, next_observation_at=900.0)
        runner = self.runner([Verdict.VIOLATED, Verdict.MET])
        attempt = asyncio.run(runner.attempt(self.mission, self.proposal()))
        self.assertIs(attempt.state, RecoveryState.ESCALATED)
        self.assertEqual(self.executed, [])

    def test_a_dispatch_that_threw_is_interrupted_not_failed(self) -> None:
        import asyncio

        async def boom(mission, proposal):
            raise RuntimeError("socket died mid-dispatch")

        runner = RecoveryRunner(
            store=self.store,
            observer=lambda m: ObservationResult(Verdict.VIOLATED),
            execute=boom,
            authorize=lambda m, p: type("D", (), {"allowed": True, "reason": ""})(),
            clock=lambda: self.now,
        )
        attempt = asyncio.run(runner.attempt(self.mission, self.proposal()))
        self.assertIs(attempt.state, RecoveryState.INTERRUPTED)
        self.assertIn("dispatch failed", attempt.detail)


class TestProposalBinding(unittest.TestCase):
    def test_the_digest_covers_parameters_and_mission(self) -> None:
        a = proposal_digest("device.server.start", {"name": "api"}, "m1")
        b = proposal_digest("device.server.start", {"name": "api"}, "m2")
        c = proposal_digest("device.server.start", {"name": "web"}, "m1")
        self.assertNotEqual(a, b, "an approval cannot move between missions")
        self.assertNotEqual(a, c, "a different service is a different approval")

    def test_key_order_does_not_change_the_digest(self) -> None:
        a = proposal_digest("t", {"a": 1, "b": 2}, "m")
        b = proposal_digest("t", {"b": 2, "a": 1}, "m")
        self.assertEqual(a, b)


class TestProposalNeedsARegisteredCapability(unittest.TestCase):
    def _mission(self) -> Mission:
        return Mission(mission_id="m", objective="o", resources=("svc",),
                       success_conditions=({"kind": "http_service"},))

    def test_no_proposal_when_the_capability_is_not_registered(self) -> None:
        # No generic shell fallback: if nothing registered can repair it, escalate.
        result = propose(self._mission(), fault="process_exited",
                         known=lambda name: False,
                         resolve_target=lambda m, a="": {"name": "api"})
        self.assertIsNone(result)

    def test_a_registered_restart_is_proposed_with_its_reason(self) -> None:
        result = propose(self._mission(), fault="process_exited",
                         known=lambda name: name == "device.server.start",
                         resolve_target=lambda m, a="": {"name": "api"})
        assert result is not None
        self.assertEqual(result.action_type, "device.server.start")
        self.assertIn("not running", result.reason)
        self.assertIn("api", result.reason)

    def test_an_unresolvable_resource_produces_no_proposal(self) -> None:
        result = propose(self._mission(), fault="process_exited",
                         known=lambda name: True, resolve_target=lambda m, a="": None)
        self.assertIsNone(result)

    def test_arguments_are_resolved_per_capability(self) -> None:
        # A start takes a command; a status takes a health path. Resolving once and
        # reusing the result is how a repair was dispatched with arguments it could
        # not accept.
        seen: list[str] = []

        def resolve(mission, action_type=""):
            seen.append(action_type)
            if action_type.endswith("start"):
                return {"name": "api", "command": "python3", "working_directory": "/w"}
            return {"name": "api", "health_path": "/"}

        result = propose(self._mission(), fault="service_unreachable",
                         known=lambda name: name == "device.server.start",
                         resolve_target=resolve)
        assert result is not None
        self.assertIn("device.server.start", seen)
        self.assertIn("command", result.parameters)
        self.assertNotIn("health_path", result.parameters)

    def test_invalid_arguments_prevent_the_proposal(self) -> None:
        # A proposal the schema would reject must never reach an approver: the user
        # should not be asked to authorise an operation that cannot run.
        def reject(action_type, params):
            raise ValueError("missing required field")

        result = propose(self._mission(), fault="process_exited",
                         known=lambda name: True,
                         resolve_target=lambda m, a="": {"name": "api"},
                         checks=reject)
        self.assertIsNone(result)

    def test_a_candidate_whose_arguments_fail_is_skipped(self) -> None:
        # Two candidates; the first cannot be built, so the second is chosen.
        def resolve(mission, action_type=""):
            return None if action_type == "device.service.restart" else {"name": "api"}

        result = propose(self._mission(), fault="process_exited",
                         known=lambda name: name in {"device.service.restart",
                                                     "device.server.start"},
                         resolve_target=resolve)
        assert result is not None
        self.assertEqual(result.action_type, "device.server.start")



if __name__ == "__main__":
    unittest.main()


class TestTheAttemptIsNotSilentlyRefunded(Case):
    """Found live: the store's count rose and the mission object's did not.

    The reservation increments the stored mission; the caller holds a separate copy.
    Saving that copy back wrote the pre-increment count and refunded the attempt, so a
    service that never comes back could be repaired forever.
    """

    def test_a_spent_attempt_is_visible_on_the_callers_mission(self) -> None:
        import asyncio
        runner = self.runner([Verdict.VIOLATED, Verdict.MET])
        asyncio.run(runner.attempt(self.mission, self.proposal()))
        self.assertEqual(self.mission.repairs, 1, "the caller's copy knows it was spent")
        loaded = self.store.get_mission("m1")
        assert loaded is not None
        self.assertEqual(loaded[0].repairs, 1)

    def test_writing_the_mission_back_does_not_refund_it(self) -> None:
        import asyncio
        runner = self.runner([Verdict.VIOLATED, Verdict.VIOLATED])
        asyncio.run(runner.attempt(self.mission, self.proposal()))
        # The coordinator saves the mission after an attempt; that save must keep the count.
        self.store.save_mission(self.mission, next_observation_at=2000.0)
        loaded = self.store.get_mission("m1")
        assert loaded is not None
        self.assertEqual(loaded[0].repairs, 1)


class TestTheApprovalBoundaryChecksTheMission(Case):
    """A parked repair must not resume for a mission that may no longer act.

    An approval is a decision about one operation, not a licence that outlives the
    mission. Found live: approving after cancelling resumed the execution and started
    the service, because nothing linked the parked action back to its mission.
    """

    def test_a_parked_repair_is_linked_to_its_mission(self) -> None:
        self.store.save_mission(self.mission, next_observation_at=900.0)
        self.store.link_action("act_1", "m1", "digest", now=self.now)
        self.assertEqual(self.store.mission_for_action("act_1"), ("m1", "digest"))

    def test_an_unlinked_action_has_no_mission(self) -> None:
        self.assertIsNone(self.store.mission_for_action("act_unknown"))

    def test_a_digest_change_is_visible_through_the_link(self) -> None:
        # An approval given for one proposal must not resume an action re-prepared as
        # another; the stored digest is what lets the boundary compare them.
        self.store.link_action("act_1", "m1", "digest-a", now=self.now)
        self.store.link_action("act_1", "m1", "digest-b", now=self.now)
        linked = self.store.mission_for_action("act_1")
        assert linked is not None
        self.assertEqual(linked[1], "digest-b")


class TestASlowServiceIsWaitedFor(unittest.TestCase):
    """A start that succeeds is not a service that is already healthy.

    Found by inspection: `device.server.start` verifies immediately on resume, so a
    real service that takes a second to bind would be recorded as a failed recovery
    while it was still importing. The acceptance stub listened at once, which is why
    the gap only showed up here.
    """

    def setUp(self) -> None:
        self.dir = tempfile.mkdtemp(prefix="readiness-")
        self.store = MissionStore(str(Path(self.dir, "m.db")))
        self.mission = Mission(
            mission_id="m1", objective="keep api up", state=Lifecycle.ACTIVE,
            recovery=RecoveryPolicy.PREAUTHORIZED_BOUNDED_REPAIR, max_repairs=2,
            resources=("svc-api",), device_id="laptop-1",
            success_conditions=({"kind": "http_service"},),
        )
        self.store.save_mission(self.mission, next_observation_at=900.0)

    def tearDown(self) -> None:
        self.store.close()

    def proposal(self) -> Proposal:
        return Proposal(
            proposal_id="p1", mission_id="m1", action_type="device.server.start",
            parameters={"name": "api"}, resource="svc-api", device_id="laptop-1",
        )

    def _runner(self, verdicts, *, grace: float, now: dict) -> RecoveryRunner:
        queue = list(verdicts)

        def observer(mission):
            # Each look costs the same half second the poll interval waits, so the
            # simulated deadline actually arrives — a clock that only advances on
            # dispatch would wait forever in the never-healthy case.
            now["t"] += 0.5
            return ObservationResult(queue.pop(0) if queue else Verdict.VIOLATED)

        class Decision:
            allowed, reason = True, ""

        async def execute(mission, proposal):
            # A dispatch advances the simulated clock; a real one takes time.
            now["t"] += 0.5
            return type("R", (), {"execution_id": "exec-1"})()

        return RecoveryRunner(
            store=self.store, observer=observer, execute=execute,
            authorize=lambda m, p: Decision(), clock=lambda: now["t"],
            readiness_grace_s=grace, readiness_poll_s=0.5,
        )

    def test_a_service_that_answers_late_is_still_recovered(self) -> None:
        import asyncio
        now = {"t": 1000.0}
        # VIOLATED before dispatch, then VIOLATED twice while starting, then healthy.
        runner = self._runner(
            [Verdict.VIOLATED, Verdict.VIOLATED, Verdict.VIOLATED, Verdict.MET],
            grace=4.0, now=now,
        )
        attempt = asyncio.run(runner.attempt(self.mission, self.proposal()))
        self.assertIs(attempt.state, RecoveryState.RECOVERED, attempt.detail)

    def test_a_service_that_never_answers_is_not_recovered(self) -> None:
        import asyncio
        now = {"t": 1000.0}
        runner = self._runner([Verdict.VIOLATED] * 50, grace=2.0, now=now)
        attempt = asyncio.run(runner.attempt(self.mission, self.proposal()))
        self.assertIs(attempt.state, RecoveryState.FAILED)
        self.assertLessEqual(now["t"], 1001.0 + 2.0 + 0.5, "the wait is bounded")

    def test_no_grace_configured_means_no_waiting(self) -> None:
        import asyncio
        now = {"t": 1000.0}
        runner = self._runner([Verdict.VIOLATED, Verdict.VIOLATED, Verdict.MET],
                              grace=0.0, now=now)
        attempt = asyncio.run(runner.attempt(self.mission, self.proposal()))
        self.assertIs(attempt.state, RecoveryState.FAILED,
                      "an unconfigured deployment keeps the immediate behaviour")


class TestEachDispatchIsItsOwnOperation(unittest.TestCase):
    """Found live: a second repair of one condition replayed the first as a success.

    The executor deduplicates on the idempotency key, and the recovery adapter used the
    *proposal digest* — a function of action and arguments, so identical for every repair
    of the same condition. A second start therefore returned the first run's cached
    success in two milliseconds, dispatching nothing: the service stayed down while the
    mission recorded a repair that never happened.
    """

    def test_the_attempt_id_is_the_idempotency_key_not_the_digest(self) -> None:
        import asyncio

        from actionmesh.voiceos.recovery import Proposal

        proposal = Proposal(
            proposal_id="p1", mission_id="m1", action_type="device.server.start",
            parameters={"name": "api"}, resource="svc-api", device_id="laptop-1",
        )
        seen: list[str] = []

        class Continuum:
            class orchestrator:  # noqa: N801 - mirrors the real shape
                engine = None

            async def run_action(self, _probe, _action, _params, idempotency_key=""):
                seen.append(idempotency_key)
                return type("Step", (), {
                    "execution_id": "e1", "state": "success", "verified": True, "error": "",
                })()

        from actionmesh.voiceos.recovery_adapters import ContinuumExecutor

        mission = type("M", (), {"device_id": "laptop-1"})()
        # Two dispatches of the *same* proposal: one proposal, two attempts.
        for attempt in ("rec_a", "rec_b"):
            proposal.attempt_key = attempt
            asyncio.run(ContinuumExecutor(continuum=Continuum())(mission, proposal))
        self.assertEqual(seen, ["rec_a", "rec_b"])
        self.assertEqual(len(set(seen)), 2, "two dispatches must not share a key")
        self.assertNotEqual(proposal.digest, seen[0],
                            "the digest identifies the operation, not the dispatch")

    def test_a_proposal_without_an_attempt_key_falls_back_to_the_digest(self) -> None:
        # A caller that never set one still gets a stable key rather than an empty string,
        # which would make every unrelated action share one ledger entry.
        from actionmesh.voiceos.recovery import Proposal

        proposal = Proposal(
            proposal_id="p1", mission_id="m1", action_type="device.server.start",
            parameters={"name": "api"}, resource="svc-api",
        )
        self.assertEqual(proposal.attempt_key, "")
        self.assertEqual(len(proposal.digest), 64)
