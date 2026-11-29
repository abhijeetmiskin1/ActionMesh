"""Two missions may target one service; only one may change it at a time.

A per-mission lease keeps two *workers* off the same mission. It says nothing about two
different missions naming one service — and "start" and "stop" are each individually
authorized and jointly wrong. The provider refusing a second start of a running server
is a capability check, not coordination: it cannot see a stop and a start as a conflict.

These exercise the resource claim itself, and the two places a repair touches it: taking
it before a dispatch, and giving a reservation back when it never got one.
"""

from __future__ import annotations

import tempfile
import unittest
from pathlib import Path

from actionmesh.voiceos.continuum_mission import Lifecycle, Mission, RecoveryPolicy, Verdict
from actionmesh.voiceos.coordinator import ObservationResult
from actionmesh.voiceos.mission_store import MissionStore
from actionmesh.voiceos.recovery import Proposal, RecoveryRunner, RecoveryState


class _Base(unittest.TestCase):
    def setUp(self) -> None:
        self.dir = tempfile.mkdtemp(prefix="resource-claim-")
        self.store = MissionStore(str(Path(self.dir, "m.db")))
        self.now = 1000.0

    def tearDown(self) -> None:
        self.store.close()

    def mission(self, mission_id: str, *, max_repairs: int = 4) -> Mission:
        return Mission(
            mission_id=mission_id, objective="keep api up", state=Lifecycle.ACTIVE,
            recovery=RecoveryPolicy.PREAUTHORIZED_BOUNDED_REPAIR, max_repairs=max_repairs,
            resources=("api",), device_id="laptop-1",
            success_conditions=({"kind": "managed_process"},),
        )

    def proposal(self, mission_id: str, *, service_id: str = "svc_1") -> Proposal:
        return Proposal(
            proposal_id="p1", mission_id=mission_id, action_type="device.server.start",
            parameters={"name": "api", "command": "python3"},
            resource="api", device_id="laptop-1",
            service_id=service_id, service_revision=1,
        )


class TestTheClaimIsExclusive(_Base):
    def test_a_second_holder_is_refused_while_the_first_is_live(self) -> None:
        got, _ = self.store.claim_resource(
            "server:svc_1", holder="a", operation="device.server.start",
            mission_id="m1", now=self.now,
        )
        self.assertTrue(got)
        got, why = self.store.claim_resource(
            "server:svc_1", holder="b", operation="device.server.stop",
            mission_id="m2", now=self.now,
        )
        self.assertFalse(got, "a stop was allowed while a start held the resource")
        self.assertIn("already being changed", why)
        self.assertIn("m1", why, "the refusal names who holds it")

    def test_the_holder_may_re_claim(self) -> None:
        self.store.claim_resource("server:svc_1", holder="a", operation="start",
                                  now=self.now)
        got, _ = self.store.claim_resource("server:svc_1", holder="a", operation="start",
                                           now=self.now)
        self.assertTrue(got, "a holder renewing its own claim is not a conflict")

    def test_an_expired_claim_is_taken_over(self) -> None:
        # The holder that would have released it is gone; refusing forever would wedge
        # the resource.
        self.store.claim_resource("server:svc_1", holder="a", operation="start",
                                  mission_id="m1", now=self.now, lease_s=5.0)
        got, _ = self.store.claim_resource("server:svc_1", holder="b", operation="stop",
                                           mission_id="m2", now=self.now + 60.0)
        self.assertTrue(got)
        self.assertEqual(self.store.resource_claim("server:svc_1")["holder"], "b")

    def test_only_the_holder_can_release(self) -> None:
        self.store.claim_resource("server:svc_1", holder="a", operation="start",
                                  now=self.now)
        self.assertFalse(self.store.release_resource("server:svc_1", holder="b"))
        self.assertIsNotNone(self.store.resource_claim("server:svc_1"))
        self.assertTrue(self.store.release_resource("server:svc_1", holder="a"))
        self.assertIsNone(self.store.resource_claim("server:svc_1"))

    def test_the_claim_expires_on_its_own(self) -> None:
        self.store.claim_resource("server:svc_1", holder="a", operation="start",
                                  now=self.now, lease_s=5.0)
        self.assertTrue(self.store.holds_resource("server:svc_1", holder="a",
                                                  now=self.now + 1.0))
        self.assertFalse(self.store.holds_resource("server:svc_1", holder="a",
                                                   now=self.now + 60.0))


class TestARepairTakesTheClaimBeforeItDispatches(_Base):
    def _runner(self, verdicts, executed: list[str]) -> RecoveryRunner:
        queue = list(verdicts)

        def observer(mission):
            return ObservationResult(queue.pop(0) if queue else Verdict.MET)

        class Decision:
            allowed, reason = True, ""

        async def execute(mission, proposal):
            executed.append(mission.mission_id)
            return type("R", (), {"execution_id": f"exec-{len(executed)}"})()

        return RecoveryRunner(
            store=self.store, observer=observer, execute=execute,
            authorize=lambda m, p: Decision(), clock=lambda: self.now,
        )

    def test_the_second_mission_is_told_why_its_repair_did_not_run(self) -> None:
        self.store.save_mission(self.mission("m1"), next_observation_at=0.0)
        self.store.save_mission(self.mission("m2"), next_observation_at=0.0)
        # m1 already holds the resource — simulating a dispatch in flight.
        self.store.claim_resource("server:svc_1", holder="m1/rec_other",
                                  operation="device.server.start", mission_id="m1",
                                  now=self.now)
        executed: list[str] = []
        runner = self._runner([Verdict.VIOLATED], executed)
        attempt = runner.attempt_now(self.store.get_mission("m2")[0], self.proposal("m2"))
        self.assertIs(attempt.state, RecoveryState.CANCELLED)
        self.assertIn("already being changed", attempt.detail)
        self.assertEqual(executed, [], "nothing was dispatched for the blocked mission")

    def test_a_blocked_repair_does_not_spend_its_attempt(self) -> None:
        # The reservation is made before the claim, so a blocked dispatch must give it
        # back — otherwise a mission is billed for another mission's work.
        self.store.save_mission(self.mission("m2"), next_observation_at=0.0)
        self.store.claim_resource("server:svc_1", holder="m1/rec_other",
                                  operation="device.server.start", mission_id="m1",
                                  now=self.now)
        executed: list[str] = []
        runner = self._runner([Verdict.VIOLATED], executed)
        runner.attempt_now(self.store.get_mission("m2")[0], self.proposal("m2"))
        loaded = self.store.get_mission("m2")
        assert loaded is not None
        self.assertEqual(loaded[0].repairs, 0, "a repair that never ran was billed")

    def test_the_claim_is_released_after_a_dispatch(self) -> None:
        # The claim covers the dispatch, not the whole mission: leaving it behind would
        # block every later repair of the same service.
        self.store.save_mission(self.mission("m1"), next_observation_at=0.0)
        executed: list[str] = []
        runner = self._runner([Verdict.VIOLATED, Verdict.MET], executed)
        attempt = runner.attempt_now(self.store.get_mission("m1")[0], self.proposal("m1"))
        self.assertIs(attempt.state, RecoveryState.RECOVERED, attempt.detail)
        self.assertIsNone(self.store.resource_claim("server:svc_1"),
                          "the claim outlived the dispatch")

    def test_two_missions_take_turns_rather_than_colliding(self) -> None:
        self.store.save_mission(self.mission("m1"), next_observation_at=0.0)
        self.store.save_mission(self.mission("m2"), next_observation_at=0.0)
        executed: list[str] = []
        runner = self._runner([Verdict.VIOLATED, Verdict.MET] * 2, executed)
        first = runner.attempt_now(self.store.get_mission("m1")[0], self.proposal("m1"))
        second = runner.attempt_now(self.store.get_mission("m2")[0], self.proposal("m2"))
        self.assertIs(first.state, RecoveryState.RECOVERED, first.detail)
        self.assertIs(second.state, RecoveryState.RECOVERED, second.detail)
        self.assertEqual(executed, ["m1", "m2"], "each mission dispatched once, in turn")


class TestTheResourceKeyIsStable(_Base):
    def test_a_service_claim_uses_the_service_id_not_the_name(self) -> None:
        runner = RecoveryRunner(
            store=self.store, observer=lambda m: ObservationResult(Verdict.MET),
            execute=None, authorize=lambda m, p: None,
        )
        key = runner._resource_key(self.mission("m1"), self.proposal("m1"))
        self.assertEqual(key, "server:svc_1")

    def test_without_a_service_it_is_device_scoped(self) -> None:
        # Two projects can each have an "api"; a name alone would serialise unrelated
        # work on two different services that happen to share a label.
        runner = RecoveryRunner(
            store=self.store, observer=lambda m: ObservationResult(Verdict.MET),
            execute=None, authorize=lambda m, p: None,
        )
        proposal = self.proposal("m1", service_id="")
        self.assertEqual(runner._resource_key(self.mission("m1"), proposal),
                         "resource:laptop-1:api")


if __name__ == "__main__":
    unittest.main()