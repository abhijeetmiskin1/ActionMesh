"""An incident must say what happened, not just what went wrong.

The incident already records the failure and the diagnosis. What it did not record was
the other half: that a repair was proposed, what became of it, and whether the service
came back. A person reading the timeline saw a proposal and then nothing.

These tests also hold the line the directive draws: a repair that worked does **not**
rewrite the diagnosis. A lucky fix is not proof the original conclusion was right.
"""

from __future__ import annotations

import tempfile
import unittest
from pathlib import Path

from actionmesh.voiceos.continuum_mission import Lifecycle, Mission, RecoveryPolicy, Verdict
from actionmesh.voiceos.coordinator import ObservationResult
from actionmesh.voiceos.incidents import open_or_continue
from actionmesh.voiceos.mission_store import MissionStore
from actionmesh.voiceos.recovery import Proposal, RecoveryRunner, RecoveryState


class _Case(unittest.TestCase):
    def setUp(self) -> None:
        self.dir = tempfile.mkdtemp(prefix="incident-outcome-")
        self.store = MissionStore(str(Path(self.dir, "m.db")))
        self.now = 1000.0
        self.mission = Mission(
            mission_id="m1", objective="keep api up", state=Lifecycle.ACTIVE,
            recovery=RecoveryPolicy.PREAUTHORIZED_BOUNDED_REPAIR, max_repairs=4,
            resources=("api",), device_id="laptop-1",
            success_conditions=({"kind": "managed_process"},),
        )
        self.store.save_mission(self.mission, next_observation_at=0.0)

    def tearDown(self) -> None:
        self.store.close()

    def _incident(self, fault: str = "process_exited") -> dict:
        return open_or_continue(
            self.store, mission=self.mission, fault=fault,
            detail="api is not running", now=self.now,
        )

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

    def _proposal(self, *, incident: str) -> Proposal:
        return Proposal(
            proposal_id="p1", mission_id="m1", action_type="device.server.start",
            parameters={"name": "api", "command": "python3"},
            resource="api", device_id="laptop-1", incident=incident,
        )


class TestTheIncidentRecordsTheRepair(_Case):
    def test_a_recovered_repair_is_recorded_on_the_incident(self) -> None:
        incident = self._incident()
        executed: list[str] = []
        runner = self._runner([Verdict.VIOLATED, Verdict.MET], executed)
        attempt = runner.attempt_now(
            self.store.get_mission("m1")[0],
            self._proposal(incident=incident["incident_id"]),
        )
        self.assertIs(attempt.state, RecoveryState.RECOVERED, attempt.detail)

        stored = self.store.active_incident("m1", "api") or {}
        # The incident is still the open one — a recovered repair does not close it by
        # itself; the mission's own return to health does.
        if not stored:
            # It may already have been resolved by the runner's reflection; either way
            # the record must carry the outcome.
            stored = next(iter(self.store.incidents_for("m1")), {})
        recovery = stored.get("recovery") or {}
        self.assertEqual(recovery.get("attempt_id"), attempt.attempt_id)
        self.assertEqual(recovery.get("state"), "recovered")
        self.assertEqual(recovery.get("execution_id"), attempt.execution_id)
        self.assertEqual(recovery.get("after_verdict"), "met")

    def test_a_failed_repair_is_recorded_as_failed_not_resolved(self) -> None:
        incident = self._incident()
        executed: list[str] = []
        runner = self._runner([Verdict.VIOLATED, Verdict.VIOLATED], executed)
        attempt = runner.attempt_now(
            self.store.get_mission("m1")[0],
            self._proposal(incident=incident["incident_id"]),
        )
        self.assertIs(attempt.state, RecoveryState.FAILED, attempt.detail)
        stored = next(iter(self.store.incidents_for("m1")), {})
        recovery = stored.get("recovery") or {}
        self.assertEqual(recovery.get("state"), "failed")
        self.assertEqual(recovery.get("after_verdict"), "violated")

    def test_a_successful_repair_does_not_rewrite_the_diagnosis(self) -> None:
        # A repair that worked is not evidence the original conclusion was right. The
        # conclusion is the diagnosis's, and recovery must leave it alone.
        incident = self._incident(fault="process_exited")
        before = incident.get("conclusion")
        executed: list[str] = []
        runner = self._runner([Verdict.VIOLATED, Verdict.MET], executed)
        runner.attempt_now(
            self.store.get_mission("m1")[0],
            self._proposal(incident=incident["incident_id"]),
        )
        stored = next(iter(self.store.incidents_for("m1")), {})
        self.assertEqual(stored.get("conclusion"), before,
                         "recovery rewarded a lucky fix by rewriting the diagnosis")

    def test_an_attempt_with_no_incident_is_simply_not_recorded(self) -> None:
        # An unattributed violation produces no incident id, and the repair must still
        # complete — recording is best-effort, not a precondition.
        executed: list[str] = []
        runner = self._runner([Verdict.VIOLATED, Verdict.MET], executed)
        attempt = runner.attempt_now(
            self.store.get_mission("m1")[0], self._proposal(incident=""),
        )
        self.assertIs(attempt.state, RecoveryState.RECOVERED, attempt.detail)
        self.assertEqual(executed, ["m1"])

    def test_an_unknown_incident_id_does_not_fail_the_repair(self) -> None:
        executed: list[str] = []
        runner = self._runner([Verdict.VIOLATED, Verdict.MET], executed)
        attempt = runner.attempt_now(
            self.store.get_mission("m1")[0], self._proposal(incident="inc_missing"),
        )
        self.assertIs(attempt.state, RecoveryState.RECOVERED, attempt.detail)

    def test_repeated_repairs_keep_a_bounded_history(self) -> None:
        incident = self._incident()
        for _ in range(12):
            executed: list[str] = []
            runner = self._runner([Verdict.VIOLATED, Verdict.VIOLATED], executed)
            runner.attempt_now(
                self.store.get_mission("m1")[0],
                self._proposal(incident=incident["incident_id"]),
            )
        stored = next(iter(self.store.incidents_for("m1")), {})
        history = stored.get("recovery_history") or []
        self.assertLessEqual(len(history), 10, "the history is bounded")
        self.assertGreater(len(history), 1, "more than one repair was recorded")


class TestTheRecorderRefusesTheWrongIncident(_Case):
    def test_an_unknown_incident_is_reported_not_invented(self) -> None:
        wrote = self.store.record_incident_outcome(
            "inc_does_not_exist", attempt_id="rec_1", state="recovered", now=self.now,
        )
        self.assertFalse(wrote)
        self.assertEqual(self.store.incidents_for("m1"), [])

    def test_the_outcome_needs_an_existing_incident_to_attach_to(self) -> None:
        incident = self._incident()
        wrote = self.store.record_incident_outcome(
            incident["incident_id"], attempt_id="rec_1", state="recovered",
            execution_id="exec_1", after={"verdict": "met"}, now=self.now,
        )
        self.assertTrue(wrote)
        stored = next(iter(self.store.incidents_for("m1")), {})
        self.assertEqual(stored["recovery"]["attempt_id"], "rec_1")


if __name__ == "__main__":
    unittest.main()