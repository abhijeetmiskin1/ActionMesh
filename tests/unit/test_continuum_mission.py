"""Continuum X D-02/D-05 — lifecycle vs verdict, and one owner at a time.

The failures held shut here: a status field that cannot say "broken but idle", an
observation that could not run being reported as a violation, and two workers both
believing they own a mission after the first one died.
"""

from __future__ import annotations

import unittest

from actionmesh.voiceos.continuum_mission import (
    Lifecycle,
    Mission,
    Ownership,
    RecoveryPolicy,
    TransitionError,
    Verdict,
    begin_repair,
    record_observation,
    transition,
)


def _mission(**kwargs) -> Mission:
    options = {"mission_id": "m1", "objective": "keep the API up"}
    options.update(kwargs)
    return Mission(**options)


class TestLifecycleAndVerdictAreSeparate(unittest.TestCase):
    def test_a_mission_can_be_active_with_a_violated_goal(self) -> None:
        # The service is down, nothing is being repaired yet. One status field could
        # not say this, and that is exactly the state a user most needs to see.
        mission = _mission(state=Lifecycle.ACTIVE, verdict=Verdict.VIOLATED)
        self.assertIs(mission.state, Lifecycle.ACTIVE)
        self.assertIs(mission.verdict, Verdict.VIOLATED)

    def test_an_observation_that_could_not_run_is_unknown_not_violated(self) -> None:
        # A forbidden capability or an offline device tells you nothing about health.
        mission = record_observation(_mission(), Verdict.UNKNOWN, now=100.0)
        self.assertIs(mission.verdict, Verdict.UNKNOWN)
        self.assertEqual(mission.verdict_at, 100.0)

    def test_the_verdict_carries_the_time_it_was_observed(self) -> None:
        # "Met an hour ago" is the past, not the present.
        mission = record_observation(_mission(), Verdict.MET, evidence=("exec:1",), now=50.0)
        self.assertEqual(mission.verdict_at, 50.0)
        self.assertIn("exec:1", mission.evidence)

    def test_evidence_accumulates_without_duplicates(self) -> None:
        mission = record_observation(_mission(), Verdict.MET, evidence=("exec:1",))
        record_observation(mission, Verdict.MET, evidence=("exec:1", "exec:2"))
        self.assertEqual(mission.evidence, ("exec:1", "exec:2"))


class TestTransitionsAreEnforced(unittest.TestCase):
    def test_the_normal_lifecycle_walks(self) -> None:
        mission = _mission()
        for state in (Lifecycle.READY, Lifecycle.ACTIVE, Lifecycle.OBSERVING,
                      Lifecycle.RECOVERING, Lifecycle.VERIFYING, Lifecycle.ACTIVE):
            transition(mission, state)
            self.assertIs(mission.state, state)

    def test_a_cancelled_mission_cannot_be_revived(self) -> None:
        mission = _mission(state=Lifecycle.CANCELLED)
        with self.assertRaises(TransitionError):
            transition(mission, Lifecycle.ACTIVE)

    def test_an_impossible_transition_is_refused_rather_than_absorbed(self) -> None:
        mission = _mission(state=Lifecycle.OBSERVING)
        with self.assertRaises(TransitionError):
            transition(mission, Lifecycle.DRAFT)

    def test_an_expired_mission_cannot_become_active(self) -> None:
        mission = _mission(state=Lifecycle.READY, expires_at=100.0)
        with self.assertRaises(TransitionError):
            transition(mission, Lifecycle.ACTIVE, now=200.0)
        # It may still be marked expired, which is what happened to it.
        transition(mission, Lifecycle.EXPIRED, now=200.0)

    def test_paused_and_blocked_may_not_dispatch(self) -> None:
        self.assertFalse(Lifecycle.PAUSED.may_dispatch)
        self.assertFalse(Lifecycle.BLOCKED.may_dispatch)
        self.assertTrue(Lifecycle.ACTIVE.may_dispatch)
        self.assertFalse(Lifecycle.CANCELLED.may_dispatch)


class TestRepairBudgetIsBounded(unittest.TestCase):
    def test_each_repair_spends_one_attempt(self) -> None:
        mission = _mission(state=Lifecycle.ACTIVE, recovery=RecoveryPolicy.APPROVAL_REQUIRED,
                           max_repairs=2)
        begin_repair(mission)
        self.assertEqual(mission.repairs, 1)
        begin_repair(mission)
        with self.assertRaises(TransitionError):
            begin_repair(mission)
        self.assertEqual(mission.repairs_remaining, 0)

    def test_an_observe_only_mission_may_not_repair(self) -> None:
        mission = _mission(recovery=RecoveryPolicy.OBSERVE_ONLY, max_repairs=5)
        with self.assertRaises(TransitionError):
            begin_repair(mission)

    def test_the_attempt_is_spent_before_dispatch_not_after(self) -> None:
        # Counting only completed repairs would let a crash loop retry forever.
        mission = _mission(recovery=RecoveryPolicy.PREAUTHORIZED_BOUNDED_REPAIR, max_repairs=1)
        begin_repair(mission)
        self.assertEqual(mission.repairs, 1, "an interrupted attempt still counts")

    def test_an_approval_required_repair_needs_a_person(self) -> None:
        self.assertTrue(RecoveryPolicy.APPROVAL_REQUIRED.needs_approval)
        self.assertFalse(RecoveryPolicy.PREAUTHORIZED_BOUNDED_REPAIR.needs_approval)


class TestOwnershipFencesTheOldHolder(unittest.TestCase):
    def test_only_one_holder_at_a_time(self) -> None:
        owner = Ownership(lease_seconds=30)
        first = owner.acquire("m1", "worker-a", now=0.0)
        assert first is not None
        self.assertIsNone(owner.acquire("m1", "worker-b", now=1.0))

    def test_an_expired_lease_can_be_taken_over(self) -> None:
        owner = Ownership(lease_seconds=10)
        first = owner.acquire("m1", "worker-a", now=0.0)
        assert first is not None
        second = owner.acquire("m1", "worker-b", now=100.0)
        assert second is not None
        self.assertEqual(second.holder, "worker-b")
        self.assertNotEqual(second.epoch, first.epoch)

    def test_after_takeover_the_old_holder_cannot_write(self) -> None:
        # The first worker's clock may still say its lease is good; the epoch says no.
        owner = Ownership(lease_seconds=10)
        first = owner.acquire("m1", "worker-a", now=0.0)
        assert first is not None
        owner.acquire("m1", "worker-b", now=100.0)
        self.assertFalse(owner.holds("m1", "worker-a", first.epoch, now=100.0))
        self.assertTrue(owner.holds("m1", "worker-b", 2, now=100.0))

    def test_a_renewal_keeps_the_epoch_so_a_takeover_is_detectable(self) -> None:
        owner = Ownership(lease_seconds=10)
        first = owner.acquire("m1", "worker-a", now=0.0)
        assert first is not None
        renewed = owner.renew("m1", "worker-a", now=5.0)
        assert renewed is not None
        self.assertEqual(renewed.epoch, first.epoch)

    def test_an_expired_lease_is_reported_abandoned(self) -> None:
        owner = Ownership(lease_seconds=10)
        owner.acquire("m1", "worker-a", now=0.0)
        self.assertEqual(owner.abandoned(now=5.0), ())
        self.assertEqual(owner.abandoned(now=11.0), ("m1",))

    def test_a_holder_may_release_its_own_lease_only(self) -> None:
        owner = Ownership(lease_seconds=10)
        owner.acquire("m1", "worker-a", now=0.0)
        self.assertFalse(owner.release("m1", "worker-b"))
        self.assertTrue(owner.release("m1", "worker-a"))
        self.assertIsNotNone(owner.acquire("m1", "worker-b", now=0.0))


class TestPersistence(unittest.TestCase):
    def test_a_mission_round_trips_with_its_budget_and_verdict(self) -> None:
        mission = _mission(
            state=Lifecycle.OBSERVING, verdict=Verdict.VIOLATED, verdict_at=42.0,
            repairs=1, max_repairs=3, recovery=RecoveryPolicy.PREAUTHORIZED_BOUNDED_REPAIR,
            resources=("service:api",), evidence=("exec:7",),
        )
        restored = Mission.from_dict(mission.as_dict())
        self.assertIs(restored.state, Lifecycle.OBSERVING)
        self.assertIs(restored.verdict, Verdict.VIOLATED)
        self.assertEqual(restored.verdict_at, 42.0)
        self.assertEqual(restored.repairs, 1)
        self.assertEqual(restored.repairs_remaining, 2)
        self.assertEqual(restored.resources, ("service:api",))

    def test_an_unknown_state_does_not_crash_the_load(self) -> None:
        restored = Mission.from_dict({"mission_id": "m", "objective": "o", "state": "vibing"})
        self.assertIs(restored.state, Lifecycle.DRAFT)


if __name__ == "__main__":
    unittest.main()
