"""Restart reconciliation — what a fresh process may honestly say about inherited work.

Each case is a different way a restart could lie, and the tests hold it shut:

* an approval answered twice dispatching one repair twice;
* a parked repair whose execution did not survive still advertising an approval;
* an in-flight attempt whose effect is unknown being re-dispatched;
* a pid that now belongs to another process being adopted as this agent's child.

The negative controls matter most here: a reconciliation that "recovered" everything it
found would pass a happy-path test while silently replaying side effects.
"""

from __future__ import annotations

import asyncio
import tempfile
import threading
import unittest
from pathlib import Path

from actionmesh.voiceos.continuum_mission import Lifecycle, Mission, RecoveryPolicy, Verdict
from actionmesh.voiceos.coordinator import ObservationResult
from actionmesh.voiceos.mission_store import MissionStore
from actionmesh.voiceos.reconciliation import (
    reconcile_attempts,
    reconcile_managed_processes,
    restore_parked_approvals,
)
from actionmesh.voiceos.recovery import Proposal, RecoveryState


class _MissionCase(unittest.TestCase):
    def setUp(self) -> None:
        self.dir = tempfile.mkdtemp(prefix="reconcile-")
        self.store = MissionStore(str(Path(self.dir, "m.db")))
        self.mission = Mission(
            mission_id="m1", objective="keep api up", state=Lifecycle.WAITING_APPROVAL,
            recovery=RecoveryPolicy.APPROVAL_REQUIRED, max_repairs=2, repairs=1,
            resources=("svc-api",), device_id="laptop-1",
            success_conditions=({"kind": "http_service"},),
        )
        self.store.save_mission(self.mission, next_observation_at=900.0)

    def tearDown(self) -> None:
        self.store.close()

    def proposal(self) -> Proposal:
        return Proposal(
            proposal_id="prop_1", mission_id="m1", action_type="device.server.start",
            parameters={"name": "api", "command": "python3"},
            resource="svc-api", device_id="laptop-1", reason="api is stopped",
        )

    def attempt(self, *, state: RecoveryState, action_id: str = "act_1") -> None:
        from actionmesh.voiceos.recovery import RecoveryAttempt

        record = RecoveryAttempt(
            attempt_id="rec_1", proposal=self.proposal(), state=state,
            action_id=action_id, execution_id="exec_1",
        )
        self.store.save_attempt(record)


class TestOneDecisionPerRepair(_MissionCase):
    """A duplicate approval must not dispatch the same repair twice."""

    def test_a_second_claim_is_refused(self) -> None:
        self.store.link_action(
            "act_1", "m1", self.proposal().digest, now=1.0,
            action_type="device.server.start", parameters={"name": "api"},
        )
        first, _ = self.store.claim_action_decision("act_1", decision="approved", now=2.0)
        second, why = self.store.claim_action_decision("act_1", decision="approved", now=2.0)
        self.assertTrue(first)
        self.assertFalse(second, "one approval may produce exactly one dispatch")
        self.assertIn("already decided", why)

    def test_concurrent_claims_let_exactly_one_through(self) -> None:
        self.store.link_action("act_1", "m1", "digest", now=1.0)
        results: list[bool] = []
        barrier = threading.Barrier(8)

        def claim() -> None:
            barrier.wait()
            allowed, _ = self.store.claim_action_decision(
                "act_1", decision="approved", now=2.0
            )
            results.append(allowed)

        threads = [threading.Thread(target=claim) for _ in range(8)]
        for thread in threads:
            thread.start()
        for thread in threads:
            thread.join()
        self.assertEqual(sum(1 for value in results if value), 1, results)

    def test_releasing_a_refused_decision_allows_a_real_one(self) -> None:
        self.store.link_action("act_1", "m1", "digest", now=1.0)
        self.store.claim_action_decision("act_1", decision="approved", now=2.0)
        self.store.release_action_decision("act_1", now=3.0)
        allowed, _ = self.store.claim_action_decision("act_1", decision="approved", now=4.0)
        self.assertTrue(allowed, "a refused resume must not consume the approval")


class TestParkedRepairsAcrossARestart(_MissionCase):
    """An approval for an operation nobody can name is not one anybody can honour."""

    def test_a_parked_repair_that_survived_is_confirmed(self) -> None:
        self.attempt(state=RecoveryState.WAITING_APPROVAL)

        class Engine:
            @staticmethod
            def awaiting_approval() -> list[dict[str, object]]:
                return [{"execution_id": "exec_1", "actions": [{"action_id": "act_1"}]}]

        summary = restore_parked_approvals(self.store, Engine())
        self.assertEqual(summary["restored"], 1)
        unresolved = {row["attempt_id"] for row in self.store.unresolved_attempts()}
        self.assertIn("rec_1", unresolved, "it is still waiting and still answerable")

    def test_a_parked_repair_that_did_not_survive_is_interrupted(self) -> None:
        self.attempt(state=RecoveryState.WAITING_APPROVAL)
        self.store.link_action("act_1", "m1", "digest", now=1.0)

        class Engine:
            @staticmethod
            def awaiting_approval() -> list[dict[str, object]]:
                return []

        summary = restore_parked_approvals(self.store, Engine())
        self.assertEqual(summary["interrupted"], 1)
        binding = self.store.action_binding("act_1")
        assert binding is not None
        self.assertEqual(binding["state"], "interrupted")
        # And a later approval cannot claim it.
        allowed, why = self.store.claim_action_decision(
            "act_1", decision="approved", now=5.0
        )
        self.assertFalse(allowed, why)


class TestUnknownEffectsAreNotReplayed(_MissionCase):
    """The attempt in flight may have happened; reconciliation reads, never dispatches."""

    def _observe(self, verdict: Verdict) -> object:
        calls: list[str] = []

        async def observer(mission: Mission) -> ObservationResult:
            calls.append(mission.mission_id)
            return ObservationResult(verdict, evidence=("execution:exec_1",))

        return observer, calls

    def test_a_healthy_resource_marks_the_attempt_recovered(self) -> None:
        self.attempt(state=RecoveryState.DISPATCHING)
        observer, calls = self._observe(Verdict.MET)
        asyncio.run(reconcile_attempts(self.store, observer=observer))
        self.assertEqual(calls, ["m1"], "the resource was read exactly once")
        attempts = self.store.attempts_for("m1")
        self.assertEqual(attempts[0]["state"], RecoveryState.RECOVERED.value)
        # The reading that judged it is stored on the attempt, so a receipt can bind it.
        self.assertEqual(attempts[0]["after"].get("verdict"), "met")
        loaded = self.store.get_mission("m1")
        assert loaded is not None
        self.assertIs(loaded[0].verdict, Verdict.MET, "the verdict is the fresh observation")
        self.assertEqual(loaded[0].state, Lifecycle.ACTIVE)

    def test_an_unhealthy_resource_marks_the_attempt_failed_without_dispatch(self) -> None:
        self.attempt(state=RecoveryState.DISPATCHING)
        observer, calls = self._observe(Verdict.VIOLATED)
        asyncio.run(reconcile_attempts(self.store, observer=observer))
        self.assertEqual(calls, ["m1"])
        attempts = self.store.attempts_for("m1")
        self.assertEqual(attempts[0]["state"], RecoveryState.FAILED.value)
        self.assertEqual(attempts[0]["detail"], attempts[0]["detail"])
        self.assertIn("not replayed", attempts[0]["detail"])
        loaded = self.store.get_mission("m1")
        assert loaded is not None
        self.assertEqual(loaded[0].state, Lifecycle.ESCALATED)
        self.assertEqual(loaded[0].repairs, 1, "the budget stays spent")

    def test_an_unobservable_resource_stays_unknown(self) -> None:
        self.attempt(state=RecoveryState.DISPATCHING)
        observer, _ = self._observe(Verdict.UNKNOWN)
        asyncio.run(reconcile_attempts(self.store, observer=observer))
        attempts = self.store.attempts_for("m1")
        self.assertEqual(attempts[0]["state"], RecoveryState.UNKNOWN.value)

    def test_the_settlement_wording_follows_its_origin(self) -> None:
        # DR-06. This one function settles both an attempt a crashed process lost and an
        # approved dispatch whose effect is being verified. It labelled every one of
        # them "in flight when the process stopped", so a person reading a live repair's
        # incident was told a backend crash had happened.
        self.attempt(state=RecoveryState.DISPATCHING)
        observer, _calls = self._observe(Verdict.VIOLATED)
        asyncio.run(reconcile_attempts(self.store, observer=observer))
        restart_detail = self.store.attempts_for("m1")[0]["detail"]
        self.assertIn("process stopped", restart_detail)

        self.attempt(state=RecoveryState.DISPATCHING)
        observer, _calls = self._observe(Verdict.VIOLATED)
        asyncio.run(reconcile_attempts(self.store, observer=observer, origin="approval"))
        approval_detail = self.store.attempts_for("m1")[0]["detail"]
        self.assertIn("approved repair", approval_detail)
        self.assertNotIn("process stopped", approval_detail,
                         "a live settlement must not claim a backend crash")

    def test_a_settled_attempt_is_not_looked_at_again(self) -> None:
        self.attempt(state=RecoveryState.RECOVERED)
        observer, calls = self._observe(Verdict.MET)
        asyncio.run(reconcile_attempts(self.store, observer=observer))
        self.assertEqual(calls, [], "a settled attempt is history, not a question")


class _FakeLedger:
    def __init__(self, rows: list[dict[str, object]]) -> None:
        self._rows = rows

    def running_dispatches(self) -> list[dict[str, object]]:
        return self._rows


class _FakeRegistry:
    def __init__(self) -> None:
        self.adopted: list[object] = []
        self._servers: dict[str, object] = {}

    def find_server(self, name: str) -> object | None:
        return self._servers.get(name)

    def adopt_reconciled(self, record: object) -> bool:
        self.adopted.append(record)
        return True


class _FakeProvider:
    def __init__(self, rows: list[dict[str, object]]) -> None:
        self.ledger = _FakeLedger(rows)
        self.processes = _FakeRegistry()


class TestManagedProcessesOnlyByIdentity(unittest.TestCase):
    """A live pid alone must never be enough to adopt a child as this agent's own."""

    def _row(self, **overrides: object) -> dict[str, object]:
        row: dict[str, object] = {
            "action_id": "act_1", "execution_id": "exec_1", "process_id": "proc_0001",
            "kind": "server", "pid": 4321, "pgid": 4321, "state": "running",
            "identity": "darwin:501:1000.000001:2", "label": "api",
        }
        row.update(overrides)
        return row

    def test_a_matching_identity_is_adopted(self) -> None:
        from actionmesh.agent.processes import ProcessObservation

        provider = _FakeProvider([self._row()])
        summary = reconcile_managed_processes(
            provider, known_identity=lambda pid, identity: ProcessObservation.RUNNING
        )
        self.assertEqual(summary["running"], 1)
        self.assertEqual(summary["adopted"], 1)
        self.assertEqual(len(provider.processes.adopted), 1)

    def test_a_reused_pid_is_not_adopted(self) -> None:
        from actionmesh.agent.processes import ProcessObservation

        provider = _FakeProvider([self._row()])
        summary = reconcile_managed_processes(
            provider, known_identity=lambda pid, identity: ProcessObservation.GONE
        )
        self.assertEqual(summary["gone"], 1)
        self.assertEqual(summary["adopted"], 0)
        self.assertEqual(provider.processes.adopted, [], "a gone child is not adopted")

    def test_unreadable_evidence_is_unknown_not_gone(self) -> None:
        from actionmesh.agent.processes import ProcessObservation

        provider = _FakeProvider([self._row()])
        summary = reconcile_managed_processes(
            provider, known_identity=lambda pid, identity: ProcessObservation.UNKNOWN
        )
        self.assertEqual(summary["unknown"], 1)
        self.assertEqual(summary["adopted"], 0)

    def test_a_name_already_owned_is_not_adopted_again(self) -> None:
        from actionmesh.agent.processes import ProcessObservation

        provider = _FakeProvider([self._row()])
        provider.processes._servers["api"] = object()
        summary = reconcile_managed_processes(
            provider, known_identity=lambda pid, identity: ProcessObservation.RUNNING
        )
        self.assertEqual(summary["running"], 1)
        self.assertEqual(summary["adopted"], 0, "one process must not get two records")


if __name__ == "__main__":
    unittest.main()