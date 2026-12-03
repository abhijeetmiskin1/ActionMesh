"""The coordinator loop — observe, decide, schedule, and keep other missions alive.

These drive the real store, so they exercise durability and the lease together rather
than a mock of each. The properties held shut: a failed observation is not a violation,
a violation is not permission to repair, and one bad mission does not stop the rest.
"""

from __future__ import annotations

import tempfile
import unittest
from pathlib import Path

from actionmesh.voiceos.continuum_mission import Lifecycle, Mission, RecoveryPolicy, Verdict
from actionmesh.voiceos.coordinator import Coordinator, ObservationResult
from actionmesh.voiceos.mission_store import MissionStore


class Case(unittest.TestCase):
    def setUp(self) -> None:
        self.dir = tempfile.mkdtemp(prefix="coord-")
        self.store = MissionStore(str(Path(self.dir, "m.db")))
        self.now = 1000.0

    def tearDown(self) -> None:
        self.store.close()

    def mission(self, **kwargs) -> Mission:
        options = {"mission_id": "m1", "objective": "keep it up", "actor_id": "u1",
                   "state": Lifecycle.ACTIVE, "recovery": RecoveryPolicy.OBSERVE_ONLY,
                   "max_repairs": 2}
        options.update(kwargs)
        return Mission(**options)

    def due(self, mission: Mission, at: float = 900.0) -> None:
        self.store.save_mission(mission, next_observation_at=at)

    def coordinator(self, verdict: Verdict, **kwargs) -> Coordinator:
        return Coordinator(
            self.store,
            observer=lambda m: ObservationResult(verdict, evidence=("exec:1",)),
            clock=lambda: self.now,
            **kwargs,
        )


class TestObservationDrivesTheVerdict(Case):
    def test_a_healthy_observation_records_met_and_schedules_again(self) -> None:
        self.due(self.mission())
        result = self.coordinator(Verdict.MET).cycle()
        self.assertEqual(result.observed, ["m1"])
        loaded = self.store.get_mission("m1")
        assert loaded is not None
        mission, due = loaded
        self.assertIs(mission.verdict, Verdict.MET)
        self.assertIs(mission.state, Lifecycle.ACTIVE)
        self.assertGreater(due, self.now, "it scheduled the next look")

    def test_an_observer_that_raises_records_unknown_not_violated(self) -> None:
        # The check failed, not necessarily the resource.
        self.due(self.mission())
        def broken(mission):
            raise RuntimeError("probe unavailable")
        coordinator = Coordinator(self.store, observer=broken, clock=lambda: self.now)
        result = coordinator.cycle()
        self.assertEqual(result.failed, [], "the cycle itself did not fail")
        loaded = self.store.get_mission("m1")
        assert loaded is not None
        self.assertIs(loaded[0].verdict, Verdict.UNKNOWN)

    def test_unknown_and_partial_verdicts_do_not_start_recovery(self) -> None:
        self.due(self.mission(recovery=RecoveryPolicy.APPROVAL_REQUIRED))
        for verdict in (Verdict.UNKNOWN, Verdict.PARTIAL, Verdict.CONFLICTING):
            with self.subTest(verdict=verdict):
                coordinator = self.coordinator(verdict)
                coordinator.cycle()
                loaded = self.store.get_mission("m1")
                assert loaded is not None
                self.assertNotEqual(loaded[0].state, Lifecycle.WAITING_APPROVAL)
                self.due(self.mission(recovery=RecoveryPolicy.APPROVAL_REQUIRED))


class TestViolationIsNotPermission(Case):
    def test_observe_only_never_waits_for_approval(self) -> None:
        self.due(self.mission(recovery=RecoveryPolicy.OBSERVE_ONLY))
        self.coordinator(Verdict.VIOLATED).cycle()
        loaded = self.store.get_mission("m1")
        assert loaded is not None
        self.assertIs(loaded[0].state, Lifecycle.ACTIVE)
        self.assertIs(loaded[0].verdict, Verdict.VIOLATED)

    def test_approval_required_waits_for_a_person(self) -> None:
        self.due(self.mission(recovery=RecoveryPolicy.APPROVAL_REQUIRED))
        self.coordinator(Verdict.VIOLATED).cycle()
        loaded = self.store.get_mission("m1")
        assert loaded is not None
        self.assertIs(loaded[0].state, Lifecycle.WAITING_APPROVAL)
        self.assertIn("approval", loaded[0].reason)

    def test_a_spent_budget_escalates_instead_of_repairing(self) -> None:
        self.due(self.mission(recovery=RecoveryPolicy.APPROVAL_REQUIRED,
                              max_repairs=1, repairs=1))
        self.coordinator(Verdict.VIOLATED).cycle()
        loaded = self.store.get_mission("m1")
        assert loaded is not None
        self.assertIs(loaded[0].state, Lifecycle.ESCALATED)
        self.assertIn("budget", loaded[0].reason)

    def test_an_escalated_mission_keeps_its_schedule(self) -> None:
        # The escalation is for a person to read; the resource may still recover.
        self.due(self.mission(recovery=RecoveryPolicy.APPROVAL_REQUIRED,
                              max_repairs=1, repairs=1))
        self.coordinator(Verdict.VIOLATED).cycle()
        loaded = self.store.get_mission("m1")
        assert loaded is not None
        self.assertIsNotNone(loaded[1])


class TestOneFailureDoesNotStopOthers(Case):
    def test_a_broken_mission_is_paused_and_the_rest_are_observed(self) -> None:
        self.due(self.mission(mission_id="good"))
        self.due(self.mission(mission_id="bad"))

        def observer(mission):
            if mission.mission_id == "bad":
                raise RuntimeError("boom")
            return ObservationResult(Verdict.MET)

        # The observer raising is caught per-mission; both should be recorded.
        result = Coordinator(self.store, observer=observer, clock=lambda: self.now).cycle()
        self.assertIn("good", result.observed)
        self.assertIn("bad", result.observed, "the failure is recorded as unknown, not skipped")

    def test_an_observer_crash_that_escapes_still_leaves_the_store_consistent(self) -> None:
        self.due(self.mission())

        def observer(mission):
            raise KeyboardInterrupt("simulated hardware fault")

        # KeyboardInterrupt is not an Exception; the cycle lets it out, but the lease
        # must be released so the mission is not stuck behind a dead owner.
        coordinator = Coordinator(self.store, observer=observer, clock=lambda: self.now)
        with self.assertRaises(KeyboardInterrupt):
            coordinator.cycle()
        self.assertIsNotNone(
            self.store.claim("m1", "other", now=self.now, lease_s=10.0),
            "the lease was released despite the crash",
        )


class TestLeasePreventsDuplicates(Case):
    def test_a_second_coordinator_skips_a_mission_the_first_owns(self) -> None:
        self.due(self.mission())
        # Claim without releasing, simulating a live worker mid-cycle.
        self.store.claim("m1", "a", now=self.now, lease_s=60.0)
        second = Coordinator(self.store, observer=lambda m: ObservationResult(Verdict.MET),
                             holder="b", clock=lambda: self.now)
        result = second.cycle()
        self.assertEqual(result.observed, [])
        self.assertIn("m1", result.skipped)


class TestExpiry(Case):
    def test_a_due_mission_past_its_expiry_is_marked_expired(self) -> None:
        self.due(self.mission(expires_at=500.0))
        self.coordinator(Verdict.MET).cycle()
        loaded = self.store.get_mission("m1")
        assert loaded is not None
        self.assertIs(loaded[0].state, Lifecycle.EXPIRED)

    def test_a_terminal_mission_is_not_observed(self) -> None:
        self.due(self.mission(state=Lifecycle.CANCELLED))
        result = self.coordinator(Verdict.MET).cycle()
        self.assertEqual(result.observed, [])


if __name__ == "__main__":
    unittest.main()


class TestPolicyIsWhatBlocksRepair(Case):
    """A test that distinguishes "the policy blocked it" from "it fell through".

    The earlier tests asserted the mission stayed ACTIVE, which is also what the last
    branch of the violation handler does — so removing the policy guards changed
    nothing they could see. This asserts the *reason* the mission is not waiting, which
    only the policy branch produces.
    """

    def test_observe_only_records_that_it_observed_and_will_not_repair(self) -> None:
        self.due(self.mission(recovery=RecoveryPolicy.OBSERVE_ONLY))
        self.coordinator(Verdict.VIOLATED).cycle()
        loaded = self.store.get_mission("m1")
        assert loaded is not None
        mission = loaded[0]
        self.assertIs(mission.verdict, Verdict.VIOLATED)
        # It did not wait for approval, and it did not escalate: it kept observing.
        self.assertIs(mission.state, Lifecycle.ACTIVE)
        self.assertEqual(mission.repairs, 0, "no attempt was consumed")
        self.assertNotIn("approval", mission.reason)
        self.assertNotIn("budget", mission.reason)

    def test_a_preauthorized_mission_is_not_waiting_for_approval(self) -> None:
        # The one policy that may repair without waiting each time still does not
        # transition to WAITING_APPROVAL; only APPROVAL_REQUIRED does.
        self.due(self.mission(recovery=RecoveryPolicy.PREAUTHORIZED_BOUNDED_REPAIR))
        self.coordinator(Verdict.VIOLATED).cycle()
        loaded = self.store.get_mission("m1")
        assert loaded is not None
        self.assertIs(loaded[0].state, Lifecycle.ACTIVE)

    def test_only_approval_required_waits(self) -> None:
        for policy, expected_wait in (
            (RecoveryPolicy.OBSERVE_ONLY, False),
            (RecoveryPolicy.NOTIFY_ONLY, False),
            (RecoveryPolicy.PROPOSE_REPAIR, False),
            (RecoveryPolicy.APPROVAL_REQUIRED, True),
            (RecoveryPolicy.PREAUTHORIZED_BOUNDED_REPAIR, False),
        ):
            with self.subTest(policy=policy):
                mission = self.mission(mission_id=f"m-{policy.value}", recovery=policy)
                self.due(mission)
                self.coordinator(Verdict.VIOLATED).cycle()
                loaded = self.store.get_mission(mission.mission_id)
                assert loaded is not None
                waiting = loaded[0].state is Lifecycle.WAITING_APPROVAL
                self.assertEqual(waiting, expected_wait, policy.value)


class TestRecoveryCooldown(Case):
    """A per-mission cooldown delays a repeat repair; it never authorizes one."""

    def _violating(self, **kwargs):
        # A mission that has already repaired once, with a cooldown, now violated again
        # and past all earlier guards (not awaiting a decision, nothing still starting).
        mission = self.mission(recovery=RecoveryPolicy.APPROVAL_REQUIRED, max_repairs=3,
                               repairs=1, **kwargs)
        self.due(mission)
        return mission

    def test_inside_the_cooldown_no_repair_is_attempted(self) -> None:
        # last repair at t=1000, cooldown 60s, now t=1030 -> 30s remaining.
        self._violating(cooldown_s=60, last_repair_at=1000.0)
        self.now = 1030.0
        self.coordinator(Verdict.VIOLATED).cycle()
        loaded = self.store.get_mission("m1")
        assert loaded is not None
        # No new repair was spent, and the reason names the cooldown (not budget, not
        # pending approval) -- the three are distinguishable.
        self.assertEqual(loaded[0].repairs, 1)
        self.assertIn("cooldown", loaded[0].reason)
        self.assertNotIn("budget", loaded[0].reason)

    def test_after_the_cooldown_expires_the_mission_may_proceed(self) -> None:
        # Same cooldown, now past it: the cooldown must NOT be the thing that blocks it.
        self._violating(cooldown_s=60, last_repair_at=1000.0)
        self.now = 1061.0
        self.coordinator(Verdict.VIOLATED).cycle()
        loaded = self.store.get_mission("m1")
        assert loaded is not None
        # Past cooldown + approval_required => it parks for a person, NOT stuck on
        # cooldown. (Without a runner, approval_required waits for approval.)
        self.assertNotIn("cooldown", loaded[0].reason)

    def test_a_cooldown_does_not_consume_a_repair_reservation(self) -> None:
        self._violating(cooldown_s=60, last_repair_at=1000.0)
        self.now = 1005.0
        self.coordinator(Verdict.VIOLATED).cycle()
        loaded = self.store.get_mission("m1")
        assert loaded is not None
        self.assertEqual(loaded[0].repairs, 1, "waiting on cooldown must not spend budget")

    def test_cooldown_survives_a_restart_via_the_stored_timestamp(self) -> None:
        m = self._violating(cooldown_s=60, last_repair_at=1000.0)
        self.due(m)  # persisted with last_repair_at
        # A fresh store on the same file (a restart) reads the durable instant.
        reopened = MissionStore(str(Path(self.dir, "m.db")))
        try:
            loaded = reopened.get_mission("m1")
            assert loaded is not None
            self.assertEqual(loaded[0].last_repair_at, 1000.0)
            # At now=1030 it still has 30s left, computed from the stored timestamp.
            self.assertAlmostEqual(loaded[0].cooldown_remaining(now=1030.0), 30.0)
        finally:
            reopened.close()

    def test_cooldown_remaining_is_zero_without_a_cooldown(self) -> None:
        m = self.mission(cooldown_s=0, last_repair_at=1000.0)
        self.assertEqual(m.cooldown_remaining(now=1000.0), 0.0)

class TestAnInProgressAttemptSuppressesARepeatProposal(Case):
    """A repair already in progress is one open recovery, not permission for a second."""

    def _violating(self, **kwargs):
        m = self.mission(recovery=RecoveryPolicy.APPROVAL_REQUIRED, max_repairs=3,
                         repairs=1, **kwargs)
        self.due(m)
        return m

    def _attempt(self, state: str) -> None:
        self.store.save_attempt({
            "attempt_id": "a1", "mission_id": "m1", "state": state,
            "created_at": 900.0, "updated_at": 900.0,
        })

    def test_a_verifying_attempt_blocks_a_second_proposal(self) -> None:
        # Long past any start-up grace, but the attempt is still verifying: the
        # coordinator must not propose a second repair for the same fault.
        self._violating()
        self._attempt("verifying")
        self.now = 5000.0
        self.coordinator(Verdict.VIOLATED).cycle()
        loaded = self.store.get_mission("m1")
        assert loaded is not None
        self.assertEqual(loaded[0].repairs, 1, "a repair in progress must not spend budget")
        self.assertIn("in progress", loaded[0].reason)

    def test_a_settled_attempt_does_not_block_a_genuinely_new_repair(self) -> None:
        # Once the prior attempt is settled (recovered/failed), a new violation is a new
        # fault and must be allowed to proceed.
        self._violating()
        self._attempt("recovered")
        self.now = 5000.0
        self.coordinator(Verdict.VIOLATED).cycle()
        loaded = self.store.get_mission("m1")
        assert loaded is not None
        self.assertNotIn("in progress", loaded[0].reason,
                         "a settled attempt must not block a legitimate new repair")

    def test_dispatch_state_blocks_regardless_of_elapsed_time(self) -> None:
        self._violating()
        self._attempt("dispatched")
        self.now = 5000.0
        self.coordinator(Verdict.VIOLATED).cycle()
        loaded = self.store.get_mission("m1")
        assert loaded is not None
        self.assertIn("in progress", loaded[0].reason)

class TestARecoveredRepairDoesNotLeaveAStaleReason(Case):
    """A `met` verdict must not be shown next to 'observed as not holding'."""

    def test_an_autonomous_recovery_replaces_the_violation_reason(self) -> None:
        from types import SimpleNamespace

        from actionmesh.voiceos.recovery import RecoveryState

        class _Runner:
            def attempt_now(self, mission, proposal):
                # The real runner reserves budget (increments repairs) before dispatch;
                # mirror that so the test exercises the same post-dispatch path.
                mission.repairs += 1
                return SimpleNamespace(state=RecoveryState.RECOVERED,
                                       detail="http_service observed as not holding")

        m = self.mission(recovery=RecoveryPolicy.PREAUTHORIZED_BOUNDED_REPAIR,
                         max_repairs=2, resources=("svc",),
                         success_conditions=({"kind": "http_service"},))
        self.due(m)
        coord = Coordinator(
            self.store,
            observer=lambda mm: ObservationResult(Verdict.VIOLATED, reason="down",
                                                   fault="service_unreachable"),
            clock=lambda: self.now,
            recovery=_Runner(),
            # Approve every candidate capability so the runner path is actually reached
            # (otherwise the mission escalates with "no capability" and this is vacuous).
            known=lambda action_type: True,
            # And supply arguments, or propose() skips every candidate and returns None.
            resolve_target=lambda mission, action_type: (
                {"name": "svc", "command": "python3", "arguments": [], "port": 1}
            ),
        )
        coord.cycle()
        loaded = self.store.get_mission("m1")
        assert loaded is not None
        self.assertGreaterEqual(loaded[0].repairs, 1, "the runner path must have run")
        self.assertNotIn("observed as not holding", loaded[0].reason)
        self.assertIn("healthy", loaded[0].reason)
