"""Concurrency safety: what actually happens when two workers race.

Each test names a count or a side effect, not a state label. "The mission is active" is
compatible with a repair having run three times; "the provider was called once" is not.

The failures these hold shut:

* two workers both driving one mission, so a repair runs twice;
* a worker whose lease was taken over still writing, reviving a mission or refunding an
  attempt;
* two missions naming one resource both repairing it, doubling the start;
* a stale in-memory mission object saved back over a newer row.
"""

from __future__ import annotations

import asyncio
import contextlib
import tempfile
import threading
import unittest
from pathlib import Path

from actionmesh.voiceos.continuum_mission import (
    Lifecycle,
    Mission,
    RecoveryPolicy,
    Verdict,
    transition,
)
from actionmesh.voiceos.coordinator import Coordinator, ObservationResult
from actionmesh.voiceos.mission_store import MissionStore
from actionmesh.voiceos.recovery import Proposal, RecoveryRunner


class _Base(unittest.TestCase):
    def setUp(self) -> None:
        self.dir = tempfile.mkdtemp(prefix="concurrency-")
        self.store = MissionStore(str(Path(self.dir, "m.db")))
        self.now = 1000.0

    def tearDown(self) -> None:
        self.store.close()

    def mission(self, mission_id: str = "m1", **kwargs) -> Mission:
        options = {
            "mission_id": mission_id, "objective": "keep api up",
            "state": Lifecycle.ACTIVE, "recovery": RecoveryPolicy.PREAUTHORIZED_BOUNDED_REPAIR,
            "max_repairs": 2, "resources": ("svc-api",), "device_id": "laptop-1",
            "success_conditions": ({"kind": "http_service"},),
        }
        options.update(kwargs)
        return Mission(**options)


class TestOwnershipFencing(_Base):
    """A worker whose lease was taken over must not be able to write."""

    def test_a_live_lease_is_not_stolen(self) -> None:
        self.store.save_mission(self.mission(), next_observation_at=self.now)
        first = self.store.claim("m1", "worker-a", now=self.now, lease_s=60.0)
        second = self.store.claim("m1", "worker-b", now=self.now, lease_s=60.0)
        self.assertIsNotNone(first)
        self.assertIsNone(second, "a second worker must not take a live lease")
        self.assertTrue(self.store.holds("m1", "worker-a", first or 0, now=self.now))

    def test_an_expired_lease_is_taken_with_a_new_epoch(self) -> None:
        self.store.save_mission(self.mission(), next_observation_at=self.now)
        first = self.store.claim("m1", "worker-a", now=self.now, lease_s=1.0) or 0
        second = self.store.claim("m1", "worker-b", now=self.now + 5.0, lease_s=60.0) or 0
        self.assertGreater(second, first, "takeover must raise the epoch")
        self.assertFalse(
            self.store.holds("m1", "worker-a", first, now=self.now + 5.0),
            "the fenced worker must not still hold it",
        )
        self.assertTrue(self.store.holds("m1", "worker-b", second, now=self.now + 5.0))

    def test_a_stale_worker_cannot_save_over_a_newer_row(self) -> None:
        mission = self.mission()
        self.store.save_mission(mission, next_observation_at=self.now)
        stale_read = mission.updated_at
        # A different worker advances the mission.
        other = self.store.get_mission("m1")
        assert other is not None
        advanced, _ = other
        advanced.repairs = 1
        transition(advanced, Lifecycle.PAUSED, reason="a person paused it", now=self.now + 1)
        self.store.save_mission(advanced, next_observation_at=None)
        # The stale object now tries to write itself back.
        mission.updated_at = self.now + 2
        wrote = self.store.save_mission_if_current(
            mission, expected_updated_at=stale_read, next_observation_at=self.now + 9
        )
        self.assertFalse(wrote, "a stale copy must not overwrite a newer row")
        loaded = self.store.get_mission("m1")
        assert loaded is not None
        self.assertIs(loaded[0].state, Lifecycle.PAUSED)
        self.assertEqual(loaded[0].repairs, 1, "the advanced counter is not refunded")


class TestOneRepairPerResource(unittest.TestCase):
    """Two missions naming one service must not both start it."""

    def setUp(self) -> None:
        self.dir = tempfile.mkdtemp(prefix="resource-")
        self.path = str(Path(self.dir, "m.db"))
        self.store = MissionStore(self.path)

    def tearDown(self) -> None:
        self.store.close()

    def test_reservations_are_per_mission_not_per_resource(self) -> None:
        # Documenting the boundary: the budget is the mission's, and the *provider* is
        # what refuses a second start of a running server. This proves the first half is
        # atomic; the second half is test_provider's refusal.
        for mission_id in ("m1", "m2"):
            self.store.save_mission(
                Mission(mission_id=mission_id, objective="keep api up",
                        state=Lifecycle.ACTIVE,
                        recovery=RecoveryPolicy.PREAUTHORIZED_BOUNDED_REPAIR, max_repairs=2),
                next_observation_at=0.0,
            )
        first, _ = self.store.reserve_repair_detail("m1", now=1.0)
        second, _ = self.store.reserve_repair_detail("m2", now=1.0)
        self.assertTrue(first)
        self.assertTrue(second)
        again, why = self.store.reserve_repair_detail("m1", now=2.0)
        self.assertTrue(again)
        third, why = self.store.reserve_repair_detail("m1", now=3.0)
        self.assertFalse(third, "m1 spent its two attempts")
        self.assertIn("budget is spent", why)

    def test_two_workers_spending_the_same_last_attempt_is_one_winner(self) -> None:
        self.store.save_mission(
            Mission(mission_id="m1", objective="x", state=Lifecycle.ACTIVE,
                    recovery=RecoveryPolicy.PREAUTHORIZED_BOUNDED_REPAIR, max_repairs=1),
            next_observation_at=0.0,
        )
        results: list[bool] = []
        barrier = threading.Barrier(6)

        def worker() -> None:
            store = MissionStore(self.path)
            barrier.wait()
            ok, _ = store.reserve_repair_detail("m1", now=1.0)
            results.append(ok)
            store.close()

        threads = [threading.Thread(target=worker) for _ in range(6)]
        for thread in threads:
            thread.start()
        for thread in threads:
            thread.join()
        self.assertEqual(sum(1 for ok in results if ok), 1, results)


class TestTwoCoordinatorsDoNotDoubleRepair(unittest.TestCase):
    """The lease, not the policy, is what makes a second worker skip the mission."""

    def setUp(self) -> None:
        self.dir = tempfile.mkdtemp(prefix="two-workers-")
        self.path = str(Path(self.dir, "m.db"))
        self.store = MissionStore(self.path)
        self.store.save_mission(
            Mission(mission_id="m1", objective="keep api up", state=Lifecycle.ACTIVE,
                    recovery=RecoveryPolicy.PREAUTHORIZED_BOUNDED_REPAIR, max_repairs=1,
                    resources=("svc-api",), device_id="laptop-1",
                    success_conditions=({"kind": "http_service"},)),
            next_observation_at=0.0,
        )
        self.starts: list[str] = []

    def tearDown(self) -> None:
        self.store.close()

    def _coordinator(self, holder: str) -> Coordinator:
        barrier = threading.Barrier(2, timeout=10)

        def observer(mission):
            # Make the race real: both workers reach the observation together.
            with contextlib.suppress(threading.BrokenBarrierError):
                barrier.wait()
            return ObservationResult(Verdict.VIOLATED)

        class Decision:
            allowed, reason = True, ""

        async def execute(mission, proposal):
            self.starts.append(mission.mission_id)
            return type("R", (), {"execution_id": f"exec-{holder}"})()

        def authorise(mission, proposal):
            return Decision()

        runner = RecoveryRunner(
            store=self.store, observer=observer, execute=execute,
            authorize=authorise, clock=lambda: 1000.0,
        )

        def check(name, params):
            return None

        return Coordinator(
            self.store, observer=observer, holder=holder, recovery=runner,
            known=lambda name: True,
            resolve_target=lambda mission, action_type="": {"name": "api"},
            checks=check,
            clock=lambda: 1000.0,
        )

    def test_only_one_worker_dispatches_the_repair(self) -> None:
        workers = [self._coordinator("worker-a"), self._coordinator("worker-b")]
        results: list[object] = []

        def run(coordinator: Coordinator) -> None:
            try:
                results.append(coordinator.cycle())
            except Exception as exc:  # recorded, not swallowed
                results.append(exc)

        threads = [threading.Thread(target=run, args=(worker,)) for worker in workers]
        for thread in threads:
            thread.start()
        for thread in threads:
            thread.join()
        self.assertEqual(self.starts, ["m1"], f"one dispatch, got {self.starts}")
        loaded = self.store.get_mission("m1")
        assert loaded is not None
        self.assertEqual(loaded[0].repairs, 1, "the attempt was spent exactly once")


class TestCancellationDuringRecovery(unittest.TestCase):
    """A mission cancelled mid-observation must not go on to dispatch."""

    def setUp(self) -> None:
        self.dir = tempfile.mkdtemp(prefix="cancel-race-")
        self.store = MissionStore(str(Path(self.dir, "m.db")))

    def tearDown(self) -> None:
        self.store.close()

    def test_a_cancelled_mission_is_not_repaired(self) -> None:
        from actionmesh.voiceos.recovery import Proposal

        mission = Mission(
            mission_id="m1", objective="keep api up", state=Lifecycle.ACTIVE,
            recovery=RecoveryPolicy.PREAUTHORIZED_BOUNDED_REPAIR, max_repairs=2,
            resources=("svc-api",), device_id="laptop-1",
            success_conditions=({"kind": "http_service"},),
        )
        self.store.save_mission(mission, next_observation_at=0.0)
        dispatches: list[str] = []

        def observer(m: Mission) -> ObservationResult:
            # The person cancels *while* the repair is checking whether it is still needed.
            current = self.store.get_mission("m1")
            assert current is not None
            fresh, _ = current
            transition(fresh, Lifecycle.CANCELLED, reason="a person cancelled", now=1001.0)
            self.store.save_mission(fresh, next_observation_at=None)
            return ObservationResult(Verdict.VIOLATED)

        class Decision:
            allowed, reason = True, ""

        async def execute(m, p):
            dispatches.append(p.action_type)
            return type("R", (), {"execution_id": "e"})()

        runner = RecoveryRunner(
            store=self.store, observer=observer, execute=execute,
            authorize=lambda m, p: Decision(), clock=lambda: 1000.0,
        )
        proposal = Proposal(
            proposal_id="p1", mission_id="m1", action_type="device.server.start",
            parameters={"name": "api"}, resource="svc-api", device_id="laptop-1",
        )
        # The store's own mission object is the one the reservation reads; a cancellation
        # written to the row is what the guard must respect.
        attempt = asyncio.run(runner.attempt(mission, proposal))
        self.assertNotEqual(attempt.state.value, "recovered")
        # The attempt reserved against a cancelled mission is refused by the lifecycle.
        self.assertEqual(dispatches, [], "a cancelled mission must not dispatch a repair")


class TestAParkedRepairIsNotReproposed(unittest.TestCase):
    """One fault, one pending approval — not one per cycle.

    Found live in the restart acceptance: a managed-service mission observed a violation,
    parked a repair for approval, and then burned its whole budget on the next cycles
    because nothing was repaired yet (by design — it was waiting). The first approval
    then arrived to find "the repair budget is spent".
    """

    def setUp(self) -> None:
        self.dir = tempfile.mkdtemp(prefix="parked-once-")
        self.store = MissionStore(str(Path(self.dir, "m.db")))
        self.starts: list[str] = []

    def tearDown(self) -> None:
        self.store.close()

    def _coordinator(self) -> Coordinator:
        def observer(mission):
            # Always violated: nothing has been repaired, because a repair is parked.
            return ObservationResult(Verdict.VIOLATED)

        class Decision:
            allowed, reason = True, ""

        async def execute(mission, proposal):
            self.starts.append(mission.mission_id)
            return type("R", (), {"execution_id": "e"})()

        runner = RecoveryRunner(
            store=self.store, observer=observer, execute=execute,
            authorize=lambda m, p: Decision(), clock=lambda: 1000.0,
        )
        return Coordinator(
            self.store, observer=observer, holder="worker-a", recovery=runner,
            known=lambda name: True,
            resolve_target=lambda mission, action_type="": {"name": "api"},
            checks=lambda action_type, params: None,
            clock=lambda: 1000.0,
        )

    def test_a_second_cycle_does_not_spend_another_attempt(self) -> None:
        mission = Mission(
            mission_id="m1", objective="keep api up", state=Lifecycle.ACTIVE,
            recovery=RecoveryPolicy.APPROVAL_REQUIRED, max_repairs=2,
            resources=("svc-api",), device_id="laptop-1",
            success_conditions=({"kind": "http_service"},),
        )
        self.store.save_mission(mission, next_observation_at=0.0)
        # The first cycle would reserve and dispatch; simulate its parked outcome by
        # recording a pending action the way the recovery runner does.
        self.store.link_action("act_1", "m1", "digest", now=1000.0,
                               action_type="device.server.start", parameters={"name": "api"})
        coordinator = self._coordinator()
        # Make the mission due again for the second observation.
        current = self.store.get_mission("m1")
        assert current is not None
        self.store.save_mission(current[0], next_observation_at=0.0)
        result = coordinator.cycle()
        self.assertEqual(self.starts, [], "a parked repair must not be dispatched again")
        loaded = self.store.get_mission("m1")
        assert loaded is not None
        self.assertEqual(loaded[0].repairs, 0, "no attempt is reserved while one is parked")
        self.assertIn("m1", result.observed)


class TestARepairIsDispatchedOnceAndIdentitySurvives(_Base):
    """DR-01: one intended repair, one attempt identity — and one dispatch.

    Two consecutive violations of one mission are two repairs and must get two distinct
    attempt ids (each its own execution identity), while the *same* repair is never
    dispatched twice. Both were only ever observed live; this pins them at the unit
    boundary so a regression shows up before an acceptance run does.
    """

    def _proposal(self) -> Proposal:
        return Proposal(
            proposal_id="p1", mission_id="m1", action_type="device.server.start",
            parameters={"name": "api"}, resource="svc-api", device_id="laptop-1",
            reason="api is not running",
        )

    def _runner(self, execute, *, verdicts=None):
        queue = list(verdicts or [])

        def observer(mission):
            return ObservationResult(queue.pop(0) if queue else Verdict.MET)

        class Decision:
            allowed, reason = True, ""

        return RecoveryRunner(
            store=self.store, observer=observer, execute=execute,
            authorize=lambda m, p: Decision(), clock=lambda: self.now,
        )

    def test_two_repairs_get_two_attempt_ids_and_two_dispatch_keys(self) -> None:
        self.store.save_mission(self.mission(max_repairs=4), next_observation_at=0.0)
        keys: list[str] = []

        async def execute(mission, proposal):
            keys.append(proposal.attempt_key)
            return type("R", (), {"execution_id": f"exec-{len(keys)}"})()

        runner = self._runner(execute, verdicts=[Verdict.VIOLATED, Verdict.MET,
                                                 Verdict.VIOLATED, Verdict.MET])
        first = runner.attempt_now(self.store.get_mission("m1")[0], self._proposal())
        second = runner.attempt_now(self.store.get_mission("m1")[0], self._proposal())
        self.assertEqual(len(keys), 2, f"{first.detail} / {second.detail}")
        self.assertEqual(len(set(keys)), 2, "each dispatch needs its own idempotency key")
        self.assertNotEqual(first.attempt_id, second.attempt_id)
        # The digest still identifies what was proposed, so an approval keeps its meaning.
        self.assertEqual(first.proposal.digest, second.proposal.digest)

    def test_a_dispatch_that_parks_is_one_dispatch(self) -> None:
        self.store.save_mission(self.mission(max_repairs=4), next_observation_at=0.0)
        dispatches = 0

        async def execute(mission, proposal):
            nonlocal dispatches
            dispatches += 1
            return type("R", (), {"execution_id": "", "awaiting_approval": True,
                                  "action_id": "act_1"})()

        # The condition must still be violated when the repair is about to run, or it
        # is correctly skipped and this test would be asserting nothing.
        runner = self._runner(execute, verdicts=[Verdict.VIOLATED])
        attempt = runner.attempt_now(self.store.get_mission("m1")[0], self._proposal())
        self.assertEqual(dispatches, 1)
        self.assertEqual(attempt.state.value, "waiting_approval")
        # The approval is bound to the exact proposal, so a person approves this repair
        # rather than a lookalike that arrived later.
        self.assertEqual(self.store.mission_for_action("act_1")[1], attempt.proposal.digest)


class TestADispatchedRepairGetsAStartupGrace(unittest.TestCase):
    """ACTIONMESH_MISSION_READINESS_S did nothing on the synchronous repair path.

    Found by inspection: the coordinator granted the grace when the runner returned
    "dispatched"/"verifying"/"recovered", but a synchronous `attempt_now` runs the
    after-observation itself, so a successful repair returns RECOVERED and a slow one
    returns FAILED. Neither matched, so no grace was ever granted and the next cycle
    repaired a service that was merely still importing.
    """

    def setUp(self) -> None:
        self.dir = tempfile.mkdtemp(prefix="grace-")
        self.store = MissionStore(str(Path(self.dir, "m.db")))
        self.now = 1000.0
        self.dispatches = 0

    def tearDown(self) -> None:
        self.store.close()

    def _coordinator(self, verdicts: list[Verdict]) -> Coordinator:
        queue = list(verdicts)

        def observer(mission):
            # The repair "succeeded" but the service is still starting, so the
            # observation right after it is still a violation.
            return ObservationResult(queue.pop(0) if queue else Verdict.VIOLATED)

        class Decision:
            allowed, reason = True, ""

        async def execute(mission, proposal):
            self.dispatches += 1
            return type("R", (), {"execution_id": f"exec-{self.dispatches}"})()

        runner = RecoveryRunner(
            store=self.store, observer=observer, execute=execute,
            authorize=lambda m, p: Decision(), clock=lambda: self.now,
        )
        return Coordinator(
            self.store, observer=observer, holder="worker-a", recovery=runner,
            known=lambda name: True,
            resolve_target=lambda mission, action_type="": {"name": "api"},
            checks=lambda action_type, params: None,
            clock=lambda: self.now, interval_s=1.0, readiness_hold_s=8.0,
        )

    def _mission(self) -> Mission:
        return Mission(
            mission_id="m1", objective="keep api up", state=Lifecycle.ACTIVE,
            recovery=RecoveryPolicy.PREAUTHORIZED_BOUNDED_REPAIR, max_repairs=4,
            resources=("svc-api",), device_id="laptop-1",
            success_conditions=({"kind": "http_service"},),
        )

    def test_a_slow_starting_service_is_not_repaired_twice(self) -> None:
        self.store.save_mission(self._mission(), next_observation_at=0.0)
        # Cycle 1: violated, repair dispatched, still violated right after.
        # Cycle 2: violated again — but the grace says it is still starting.
        coordinator = self._coordinator([Verdict.VIOLATED, Verdict.VIOLATED,
                                         Verdict.VIOLATED])
        coordinator.cycle()
        self.assertEqual(self.dispatches, 1, "the first cycle repairs")
        # Make it due again, as the next poll would be. Without this the second cycle
        # never observes and the assertion would pass for the wrong reason.
        current = self.store.get_mission("m1")
        assert current is not None
        self.store.save_mission(current[0], next_observation_at=0.0)
        coordinator.cycle()
        self.assertEqual(self.dispatches, 1, "the grace prevents a second repair")

    def test_no_grace_means_the_immediate_behaviour(self) -> None:
        self.store.save_mission(self._mission(), next_observation_at=0.0)
        queue = [Verdict.VIOLATED] * 4

        def observer(mission):
            return ObservationResult(queue.pop(0))

        class Decision:
            allowed, reason = True, ""

        async def execute(mission, proposal):
            self.dispatches += 1
            return type("R", (), {"execution_id": "e"})()

        runner = RecoveryRunner(
            store=self.store, observer=observer, execute=execute,
            authorize=lambda m, p: Decision(), clock=lambda: self.now,
        )
        coordinator = Coordinator(
            self.store, observer=observer, holder="worker-a", recovery=runner,
            known=lambda name: True,
            resolve_target=lambda mission, action_type="": {"name": "api"},
            checks=lambda action_type, params: None,
            clock=lambda: self.now, interval_s=1.0, readiness_hold_s=0.0,
        )
        coordinator.cycle()
        # Make the mission due again: after a repair it is scheduled one interval out,
        # and the clock here does not advance.
        current = self.store.get_mission("m1")
        assert current is not None
        self.store.save_mission(current[0], next_observation_at=0.0)
        coordinator.cycle()
        self.assertEqual(self.dispatches, 2, "an unconfigured deployment keeps repairing")


class TestAParkedRepairStillGetsItsStartupGrace(unittest.TestCase):
    """A repair that parks for a person has already been dispatched.

    The service it started is not yet healthy, and the moment a person approves it the
    scheduler's next cycle observes the still-starting service. Without a start-up
    window for the parked state, that cycle reads it as a fresh violation and asks for
    a second repair for the same fault.
    """

    def setUp(self) -> None:
        self.dir = tempfile.mkdtemp(prefix="parked-grace-")
        self.store = MissionStore(str(Path(self.dir, "m.db")))
        self.now = 1000.0

    def tearDown(self) -> None:
        self.store.close()

    def _coordinator(self, executed: list[str]) -> Coordinator:
        def observer(mission):
            return ObservationResult(Verdict.VIOLATED)

        class Decision:
            allowed, reason = True, ""

        async def execute(mission, proposal):
            executed.append(mission.mission_id)
            return type("R", (), {"execution_id": "", "awaiting_approval": True,
                                  "action_id": "act_1"})()

        runner = RecoveryRunner(
            store=self.store, observer=observer, execute=execute,
            authorize=lambda m, p: Decision(), clock=lambda: self.now,
            readiness_grace_s=8.0,
        )
        return Coordinator(
            self.store, observer=observer, holder="worker-a", recovery=runner,
            known=lambda name: True,
            resolve_target=lambda mission, action_type="": {"name": "api",
                                                            "command": "python3"},
            checks=lambda action_type, params: None,
            clock=lambda: self.now, interval_s=1.0, readiness_hold_s=8.0,
        )

    def test_a_parked_repair_records_the_startup_window(self) -> None:
        mission = Mission(
            mission_id="m1", objective="keep api up", state=Lifecycle.ACTIVE,
            recovery=RecoveryPolicy.APPROVAL_REQUIRED, max_repairs=4,
            resources=("api",), device_id="laptop-1",
            success_conditions=({"kind": "managed_process"},),
        )
        self.store.save_mission(mission, next_observation_at=0.0)
        executed: list[str] = []
        coordinator = self._coordinator(executed)
        coordinator.cycle()
        self.assertEqual(len(executed), 1, "the repair was dispatched")
        self.assertIsNotNone(self.store.readiness_wait("m1"),
                             "a parked repair got no start-up window")
        self.assertGreater(float(self.store.readiness_wait("m1") or 0.0), self.now)

    def test_the_window_survives_the_approval_being_consumed(self) -> None:
        mission = Mission(
            mission_id="m2", objective="keep api up", state=Lifecycle.ACTIVE,
            recovery=RecoveryPolicy.APPROVAL_REQUIRED, max_repairs=4,
            resources=("api",), device_id="laptop-1",
            success_conditions=({"kind": "managed_process"},),
        )
        self.store.save_mission(mission, next_observation_at=0.0)
        executed: list[str] = []
        coordinator = self._coordinator(executed)
        coordinator.cycle()
        # The person approves; the decision is consumed, so the awaiting-decision guard
        # no longer holds the mission back. Only the start-up window can.
        self.store.claim_action_decision("act_1", decision="approved", now=self.now)
        self.now += 2.0
        loaded = self.store.get_mission("m2")
        assert loaded is not None
        self.assertTrue(coordinator._still_starting(loaded[0], self.now),
                        "the resource is still starting and must not be repaired again")


if __name__ == "__main__":
    unittest.main()
