"""CausalXRay's runtime — one failure is one incident, and only evidence concludes one.

The failure modes these hold shut:

* sixty cycles of one broken service becoming sixty incidents;
* a health check that failed being recorded as though it established *why*;
* an incident that never closes, so the next failure is attributed to the last one;
* an incident id that never reaches the repair it explains.
"""

from __future__ import annotations

import tempfile
import unittest
from pathlib import Path

from actionmesh.voiceos.causalxray import Fault
from actionmesh.voiceos.continuum_mission import Lifecycle, Mission, RecoveryPolicy, Verdict
from actionmesh.voiceos.coordinator import Coordinator, ObservationResult
from actionmesh.voiceos.incidents import (
    RESOLVED,
    hypotheses_of,
    observation_for,
    open_or_continue,
    resolve,
)
from actionmesh.voiceos.mission_store import MissionStore
from actionmesh.voiceos.recovery import Proposal, RecoveryAttempt, RecoveryState


def _mission(**kwargs) -> Mission:
    options = {
        "mission_id": "m1", "objective": "keep api up", "state": Lifecycle.ACTIVE,
        "recovery": RecoveryPolicy.APPROVAL_REQUIRED, "max_repairs": 2,
        "resources": ("svc-api",), "device_id": "laptop-1",
        "success_conditions": ({"kind": "http_service"},),
    }
    options.update(kwargs)
    return Mission(**options)


class TestOneFailureIsOneIncident(unittest.TestCase):
    def setUp(self) -> None:
        self.dir = tempfile.mkdtemp(prefix="incident-")
        self.store = MissionStore(str(Path(self.dir, "m.db")))
        self.mission = _mission()
        self.store.save_mission(self.mission, next_observation_at=1.0)

    def tearDown(self) -> None:
        self.store.close()

    def test_a_second_violation_continues_the_same_incident(self) -> None:
        first = open_or_continue(self.store, mission=self.mission, fault="process_exited",
                                 detail="api is stopped", now=10.0)
        second = open_or_continue(self.store, mission=self.mission, fault="process_exited",
                                  detail="api is still stopped", now=11.0)
        self.assertEqual(first["incident_id"], second["incident_id"])
        self.assertFalse(first["continued"])
        self.assertTrue(second["continued"])
        self.assertEqual(len(self.store.incidents_for("m1")), 1)

    def test_a_resolved_condition_closes_the_incident(self) -> None:
        opened = open_or_continue(self.store, mission=self.mission, fault="process_exited",
                                  now=10.0)
        closed = resolve(self.store, mission=self.mission, now=20.0)
        assert closed is not None
        self.assertEqual(closed["incident_id"], opened["incident_id"])
        self.assertEqual(closed["state"], RESOLVED)
        # And the next failure opens a new one rather than continuing a closed one.
        again = open_or_continue(self.store, mission=self.mission, fault="process_exited",
                                 now=30.0)
        self.assertNotEqual(again["incident_id"], opened["incident_id"])

    def test_resolving_with_nothing_open_returns_none(self) -> None:
        self.assertIsNone(resolve(self.store, mission=self.mission, now=10.0))

    def test_the_incident_is_stored_with_its_state(self) -> None:
        open_or_continue(self.store, mission=self.mission, fault="process_exited", now=10.0)
        self.assertIsNotNone(self.store.active_incident("m1", "svc-api"))


class TestOnlyEvidenceConcludes(unittest.TestCase):
    def setUp(self) -> None:
        self.dir = tempfile.mkdtemp(prefix="incident-fault-")
        self.store = MissionStore(str(Path(self.dir, "m.db")))
        self.mission = _mission()
        self.store.save_mission(self.mission, next_observation_at=1.0)

    def tearDown(self) -> None:
        self.store.close()

    def test_an_attributed_fault_becomes_the_conclusion(self) -> None:
        record = open_or_continue(self.store, mission=self.mission,
                                  fault="process_exited", detail="api stopped", now=10.0)
        self.assertEqual(record["conclusion"], Fault.PROCESS_EXITED.value)
        self.assertNotIn("unattributed", record)

    def test_an_unattributed_violation_concludes_unknown_cause(self) -> None:
        record = open_or_continue(self.store, mission=self.mission, fault="", now=10.0)
        self.assertEqual(record["conclusion"], Fault.UNKNOWN_CAUSE.value)
        self.assertTrue(record["unattributed"],
                        "an incident that established no cause must say so")

    def test_an_unknown_fault_name_does_not_become_a_conclusion(self) -> None:
        record = open_or_continue(self.store, mission=self.mission,
                                  fault="something_invented", now=10.0)
        self.assertEqual(record["conclusion"], Fault.UNKNOWN_CAUSE.value)
        self.assertTrue(record["unattributed"])

    def test_an_unmapped_fault_produces_no_observation(self) -> None:
        # A fault the observer names but no check establishes is not turned into a
        # neutral observation, which would let `diagnose` report a check nobody ran.
        self.assertIsNone(observation_for("port_conflict", resource="api"))

    def test_the_observation_carries_the_fault_it_attributes(self) -> None:
        observation = observation_for("process_exited", resource="api")
        assert observation is not None
        self.assertEqual(observation.bearing, "supports")
        self.assertEqual(observation.fault, Fault.PROCESS_EXITED)

    def test_a_continued_incident_keeps_its_original_conclusion_when_unattributed(self) -> None:
        first = open_or_continue(self.store, mission=self.mission,
                                 fault="process_exited", now=10.0)
        second = open_or_continue(self.store, mission=self.mission, fault="", now=11.0)
        self.assertEqual(first["incident_id"], second["incident_id"])
        self.assertEqual(second["conclusion"], Fault.PROCESS_EXITED.value,
                         "a later unattributed look does not erase a cause just established")

    def test_hypotheses_round_trip(self) -> None:
        record = open_or_continue(self.store, mission=self.mission,
                                  fault="process_exited", now=10.0)
        parsed = hypotheses_of(record)
        self.assertTrue(any(item.fault is Fault.PROCESS_EXITED for item in parsed))


class TestTheCoordinatorRecordsIncidents(unittest.TestCase):
    """The running loop is what makes an incident happen at all."""

    def setUp(self) -> None:
        self.dir = tempfile.mkdtemp(prefix="incident-loop-")
        self.store = MissionStore(str(Path(self.dir, "m.db")))
        self.mission = _mission(recovery=RecoveryPolicy.OBSERVE_ONLY)
        self.store.save_mission(self.mission, next_observation_at=0.0)

    def tearDown(self) -> None:
        self.store.close()

    def _cycle(self, verdict: Verdict, *, fault: str = "") -> Coordinator:
        def observer(mission):
            return ObservationResult(verdict, reason="observed", fault=fault)

        coordinator = Coordinator(
            self.store, observer=observer, holder="w", clock=lambda: 1000.0,
        )
        coordinator.cycle()
        return coordinator

    def test_a_violation_opens_an_incident_and_met_closes_it(self) -> None:
        coordinator = self._cycle(Verdict.VIOLATED, fault="process_exited")
        self.assertTrue(coordinator.last_incident)
        self.assertIsNotNone(self.store.active_incident("m1", "svc-api"))
        # Make it due again and observe health.
        current = self.store.get_mission("m1")
        assert current is not None
        self.store.save_mission(current[0], next_observation_at=0.0)
        self._cycle(Verdict.MET)
        self.assertIsNone(self.store.active_incident("m1", "svc-api"),
                          "a healthy observation closes the incident")

    def test_the_observers_fault_reaches_the_coordinator(self) -> None:
        coordinator = self._cycle(Verdict.VIOLATED, fault="wrong_response")
        self.assertEqual(coordinator.last_fault, "wrong_response")
        record = self.store.incidents_for("m1")[0]
        self.assertEqual(record["conclusion"], Fault.WRONG_RESPONSE.value)


class TestTheIncidentReachesTheRepair(unittest.TestCase):
    """A receipt cites the incident; the attempt has to carry its id first."""

    def test_an_attempt_stores_the_incident_it_answers(self) -> None:
        directory = tempfile.mkdtemp(prefix="incident-receipt-")
        store = MissionStore(str(Path(directory, "m.db")))
        mission = _mission()
        store.save_mission(mission, next_observation_at=1.0)
        proposal = Proposal(
            proposal_id="p1", mission_id="m1", action_type="device.server.start",
            parameters={"name": "api"}, resource="svc-api", device_id="laptop-1",
            fault="process_exited", incident="inc_123",
        )
        store.save_attempt(RecoveryAttempt(
            attempt_id="r1", proposal=proposal, state=RecoveryState.RECOVERED,
            action_id="act_1", execution_id="exec_1",
            before={"verdict": "violated"}, after={"verdict": "met"},
        ))
        attempt = store.attempts_for("m1")[0]
        self.assertEqual(attempt["incident"], "inc_123")
        from actionmesh.core.audit.recovery_receipt import build

        receipt = build(mission=mission, attempt=attempt)
        self.assertEqual(receipt.incident, "inc_123")
        store.close()


if __name__ == "__main__":
    unittest.main()