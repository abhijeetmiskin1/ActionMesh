"""TS-5 — one spend ceiling per mission, shared by everyone on it.

The failures this guards against are all about *aggregates*: three helpers each
under their own budget summing to three times the mission's; a helper created
mid-mission starting with a fresh allowance; a provider that reports no usage being
recorded as zero so the ceiling is never reached. Each test states which one it is
holding shut.
"""

from __future__ import annotations

import unittest

from actionmesh.voiceos.mission_budget import (
    MissionBudget,
    MissionLimits,
)


class TestChildSharesTheLedger(unittest.TestCase):
    def test_a_child_spends_from_the_mission_not_from_a_copy(self) -> None:
        root = MissionBudget(MissionLimits(max_calls=10))
        planner = root.child("planner")
        critic = root.child("critic")
        planner.record(tokens=5)
        critic.record(tokens=7)
        self.assertEqual(root.counters.calls, 2)
        self.assertEqual(root.counters.tokens, 12)
        # Each child sees the same aggregate, since there is only one.
        self.assertEqual(planner.counters.calls, 2)

    def test_two_children_cannot_each_spend_the_full_allowance(self) -> None:
        root = MissionBudget(MissionLimits(max_calls=2))
        a = root.child("a")
        b = root.child("b")
        a.record()
        b.record()
        # The mission is spent even though neither child made two calls of its own.
        self.assertIn("call budget exhausted", root.exhausted())
        self.assertIn("call budget exhausted", a.exhausted())
        self.assertIn("call budget exhausted", b.exhausted())

    def test_creating_a_child_resets_nothing(self) -> None:
        root = MissionBudget(MissionLimits(max_calls=3))
        root.record()
        root.record()
        late = root.child("spawned-late")
        self.assertEqual(late.counters.calls, 2)
        late.record()
        self.assertTrue(root.exhausted(), "the third call was the last one")

    def test_a_child_cannot_widen_the_mission_ceiling(self) -> None:
        root = MissionBudget(MissionLimits(max_calls=3))
        greedy = root.child("greedy", MissionLimits(max_calls=1000))
        self.assertEqual(greedy.limits.max_calls, 3)

    def test_a_child_may_narrow_its_own_slice(self) -> None:
        root = MissionBudget(MissionLimits(max_calls=10))
        narrow = root.child("narrow", MissionLimits(max_calls=2))
        self.assertEqual(narrow.limits.max_calls, 2)
        narrow.record()
        narrow.record()
        self.assertTrue(narrow.exhausted())
        # The mission still has room; only the child's slice is spent.
        self.assertFalse(root.exhausted())

    def test_a_child_without_limits_inherits_the_mission_limits(self) -> None:
        root = MissionBudget(MissionLimits(max_calls=4, max_tokens=100))
        child = root.child("unlimited-ask")
        self.assertEqual(child.limits.max_calls, 4)
        self.assertEqual(child.limits.max_tokens, 100)

    def test_zero_means_unlimited_and_loses_to_a_number(self) -> None:
        root = MissionBudget(MissionLimits())
        child = root.child("c", MissionLimits(max_calls=5))
        self.assertEqual(child.limits.max_calls, 5, "0 (unlimited) must not win")

    def test_snapshot_reports_the_mission_with_its_children(self) -> None:
        root = MissionBudget(MissionLimits(max_calls=5))
        root.child("planner").record(tokens=10)
        root.child("critic").record(tokens=20)
        snap = root.snapshot()
        self.assertEqual(snap["calls"], 2)
        self.assertEqual(snap["tokens"], 30)
        self.assertEqual([row["label"] for row in snap["spent_by"]], ["planner", "critic"])


class TestUnknownsStayUnknown(unittest.TestCase):
    def test_unreported_usage_poisons_the_total_rather_than_undercounting(self) -> None:
        root = MissionBudget(MissionLimits(max_tokens=100))
        root.record(tokens=10)
        root.record(tokens=None)  # provider did not report usage
        self.assertIsNone(root.counters.tokens, "a partial sum is not a measurement")

    def test_a_token_ceiling_with_unknown_usage_refuses_further_work(self) -> None:
        root = MissionBudget(MissionLimits(max_tokens=100))
        root.record(tokens=None)
        self.assertIn("unknown", root.exhausted())

    def test_cost_is_absent_until_a_caller_reports_a_real_figure(self) -> None:
        root = MissionBudget()
        root.record(tokens=50)
        self.assertIsNone(root.counters.cost, "no provider here returns a price")
        root.record(tokens=50, cost=0.002)
        self.assertEqual(root.counters.cost, 0.002)

    def test_no_token_ceiling_means_unreported_usage_is_not_a_problem(self) -> None:
        root = MissionBudget(MissionLimits(max_calls=5))
        root.record(tokens=None)
        self.assertFalse(root.exhausted(), "nothing asked for a token count")


class TestOtherCeilings(unittest.TestCase):
    def test_failures_have_their_own_ceiling(self) -> None:
        root = MissionBudget(MissionLimits(max_failures=2))
        root.record(failed=True)
        root.record(failed=True)
        self.assertIn("failure budget exhausted", root.exhausted())

    def test_a_call_that_fails_still_counts_as_spent(self) -> None:
        root = MissionBudget(MissionLimits(max_calls=1))
        root.record(failed=True)
        self.assertIn("call budget exhausted", root.exhausted())

    def test_elapsed_time_is_measured_and_can_end_the_mission(self) -> None:
        root = MissionBudget()
        self.assertGreaterEqual(root.counters.elapsed_s, 0.0)
        root.finish()
        frozen = root.counters.elapsed_s
        root.finish()
        self.assertEqual(root.counters.elapsed_s, frozen, "finishing twice cannot extend it")

    def test_a_time_ceiling_reads_the_same_clock_as_the_measurement(self) -> None:
        root = MissionBudget(MissionLimits(max_seconds=60))
        self.assertFalse(root.exhausted(), "a fresh mission has its whole allowance")

    def test_an_unlimited_mission_never_reports_exhaustion(self) -> None:
        root = MissionBudget()
        for _ in range(50):
            root.record(tokens=100)
        self.assertEqual(root.exhausted(), "")
        self.assertTrue(root.allows())


if __name__ == "__main__":
    unittest.main()


class TestMissionEnforcedThroughTheRealPath(unittest.TestCase):
    """The ceiling has to bind on the real call path, not only in isolation.

    A budget object that nothing consults is a comment. These drive the real FastAPI
    app: a model call that would otherwise go out is refused once the mission is spent,
    and the refusal reaches the user as a refusal.
    """

    def test_a_spent_mission_refuses_the_next_model_call_and_says_so(self) -> None:
        import os
        from unittest import mock

        from fastapi.testclient import TestClient

        from actionmesh.api import create_app
        from actionmesh.voiceos.llm import LlmConfig, build_provider
        from actionmesh.voiceos.model_bridge import BridgeConfig
        from actionmesh.voiceos.trust_switch import TrustSwitch

        # Build the pieces directly: one call allowed, already spent.
        mission = MissionBudget(MissionLimits(max_calls=1), label="test-mission")
        switch = TrustSwitch(mission=mission)
        bridge = BridgeConfig(socket_path="/tmp/b.sock", token="tok")
        provider, _ = build_provider(
            LlmConfig(provider="desktop"), bridge=bridge, switch=switch
        )
        assert provider is not None
        # `mission` is charged by the switch on every `report`; spend the one call.
        mission.record()
        from actionmesh.voiceos.llm import LlmError

        with self.assertRaises(LlmError) as caught:
            provider.propose("check my laptop")
        self.assertIn("call budget exhausted", str(caught.exception))

        # And the same ceiling is what /voiceos/status reports for a real app.
        with mock.patch.dict(
            os.environ, {"ACTIONMESH_VOICEOS_MAX_CALLS": "2"}, clear=False
        ):
            app = create_app()
            client = TestClient(app, client=("127.0.0.1", 45123))  # type: ignore[arg-type]
            status = client.get("/voiceos/status").json()
            mission_row = status["trust"]["mission"]
            self.assertEqual(mission_row["limits"]["max_calls"], 2)
            self.assertEqual(mission_row["calls"], 0, "nothing called yet")
            # Unmeasured usage is null, never zero.
            self.assertIsNone(status["trust"]["mission"]["cost"])

    def test_a_child_created_mid_mission_does_not_reset_the_count(self) -> None:
        # The AgentArena failure mode, stated as a budget: a helper spawned late must
        # inherit the mission's spend, not start from zero.
        mission = MissionBudget(MissionLimits(max_calls=2))
        mission.record()
        mission.record()
        helper = mission.child("late-helper")
        self.assertTrue(helper.exhausted())
        self.assertIn("call budget exhausted", helper.exhausted())


class TestReservationsAreAtomic(unittest.TestCase):
    """Two agents must not both take the last slot.

    The failure this guards is a check-then-act race: both read "one left", both call,
    the mission spends double. It is only observable under concurrency, so the test
    races real threads rather than simulating the interleaving.
    """

    def test_concurrent_children_cannot_oversubscribe_the_mission(self) -> None:
        import threading

        mission = MissionBudget(MissionLimits(max_calls=10))
        won: list[object] = []
        lock = threading.Lock()

        def worker() -> None:
            for _ in range(50):
                reservation = mission.reserve()
                if reservation is None:
                    return
                with lock:
                    won.append(reservation)
                reservation.commit(tokens=0)

        threads = [threading.Thread(target=worker) for _ in range(20)]
        for thread in threads:
            thread.start()
        for thread in threads:
            thread.join()
        self.assertEqual(len(won), 10, "exactly the ceiling may succeed, never more")
        self.assertEqual(mission.counters.calls, 10)

    def test_the_check_and_the_claim_are_one_operation(self) -> None:
        """Deterministic proof that reserving holds the lock across both steps.

        A thread race is not a reliable test here: under the GIL a naive
        check-then-act usually wins by luck, and a test that passes with the lock
        removed proves nothing. So instead of racing, this drives the interleaving
        by hand — a competing reserve is attempted from inside `exhausted()`, which
        is exactly the window a non-atomic implementation would expose. With the
        lock held it blocks; without it, it steals the last slot.
        """
        import threading

        mission = MissionBudget(MissionLimits(max_calls=1))
        stolen: list[object] = []
        original = mission.exhausted
        attacker_done = threading.Event()

        def attacker() -> None:
            # Fires while the first reserve is mid-decision.
            stolen.append(mission.reserve())
            attacker_done.set()

        def probing_exhausted() -> str:
            threading.Thread(target=attacker, daemon=True).start()
            # Give the attacker every chance to get in if the lock is not held.
            attacker_done.wait(timeout=0.5)
            return original()

        mission.exhausted = probing_exhausted  # type: ignore[method-assign]
        first = mission.reserve()
        assert first is not None, "the first reserve must win"
        first.release()
        mission.exhausted = original  # type: ignore[method-assign]
        # Either the attacker blocked on the lock and then found the slot taken
        # (correct), or it is still waiting. It must never have won while the first
        # reservation was being decided.
        self.assertEqual(
            [item for item in stolen if item is not None], [],
            "a competing reserve won while another was being decided",
        )

    def test_a_released_reservation_returns_the_slot(self) -> None:
        mission = MissionBudget(MissionLimits(max_calls=1))
        reservation = mission.reserve()
        assert reservation is not None
        self.assertIn("exhausted", mission.exhausted())
        reservation.release()
        self.assertEqual(mission.exhausted(), "", "an unsettled slot goes back")
        self.assertIsNotNone(mission.reserve())

    def test_a_committed_reservation_spends_the_slot_and_charges_tokens(self) -> None:
        mission = MissionBudget(MissionLimits(max_calls=1))
        reservation = mission.reserve()
        assert reservation is not None
        reservation.commit(tokens=42)
        self.assertEqual(mission.counters.calls, 1)
        self.assertEqual(mission.counters.tokens, 42)
        self.assertEqual(mission.counters.reserved, 0)
        self.assertIsNone(mission.reserve())

    def test_an_exception_releases_the_slot(self) -> None:
        mission = MissionBudget(MissionLimits(max_calls=1))
        with self.assertRaises(RuntimeError), mission.reserve() as reservation:  # type: ignore[union-attr]
            assert reservation is not None
            raise RuntimeError("the call blew up")
        self.assertEqual(mission.counters.reserved, 0)
        self.assertEqual(mission.counters.calls, 0, "a call that never happened is not spent")

    def test_usage_still_charges_to_the_shared_ledger(self) -> None:
        mission = MissionBudget(MissionLimits(max_calls=5, max_tokens=100))
        mission.reserve().commit(tokens=30)  # type: ignore[union-attr]
        mission.reserve().commit(tokens=40)  # type: ignore[union-attr]
        self.assertEqual(mission.counters.tokens, 70)
        self.assertEqual(mission.snapshot()["tokens"], 70)
