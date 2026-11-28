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
from actionmesh.voiceos.recovery import RecoveryRunner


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


if __name__ == "__main__":
    unittest.main()