"""Recovery receipts — what a receipt binds, and when one must not be issued.

The important cases are the refusals. A receipt issued from an attempt with no
after-observation would look like evidence that an independent reading confirmed the
repair, when no reading happened. So a hollow attempt must produce a reason, never a
receipt, and every field a receipt claims must come from a record that exists.
"""

from __future__ import annotations

import asyncio
import tempfile
import unittest
from pathlib import Path

from actionmesh.core.audit.log import AuditLog
from actionmesh.core.audit.recovery_receipt import (
    RECOVERY_RECEIPT_VERSION,
    MissingRecord,
    RecoveryReceipt,
    build,
    record_settled_receipt,
    validate,
)
from actionmesh.voiceos.continuum_mission import (
    Lifecycle,
    Mission,
    RecoveryPolicy,
    Verdict,
)
from actionmesh.voiceos.coordinator import ObservationResult
from actionmesh.voiceos.mission_store import MissionStore
from actionmesh.voiceos.reconciliation import reconcile_attempts
from actionmesh.voiceos.recovery import Proposal, RecoveryAttempt, RecoveryState


def _mission(**kwargs) -> Mission:
    options = {
        "mission_id": "m1", "objective": "keep the api up", "actor_id": "u1",
        "project_id": "p1", "device_id": "laptop-1", "state": Lifecycle.ACTIVE,
        "recovery": RecoveryPolicy.APPROVAL_REQUIRED, "max_repairs": 3, "repairs": 1,
        "resources": ("svc-api",),
    }
    options.update(kwargs)
    return Mission(**options)


def _attempt(**overrides):
    row = {
        "attempt_id": "rec_1", "state": "recovered",
        "action_type": "device.server.start", "proposal_digest": "digest-1",
        "execution_id": "exec_1", "action_id": "act_1",
        "before": {"verdict": "violated", "at": 1.0},
        "after": {"verdict": "met", "evidence": ["execution:exec_2"]},
        "fault": "process_exited", "proposal_id": "prop_1",
        "updated_at": 2.0,
    }
    row.update(overrides)
    return row


def _approval(**overrides):
    row = {
        "action_id": "act_1", "resource": "svc-api", "device_id": "laptop-1",
        "state": "approved",
    }
    row.update(overrides)
    return row


class TestAReceiptBindsWhatHappened(unittest.TestCase):
    def test_a_settled_attempt_produces_a_checkable_receipt(self) -> None:
        receipt = build(mission=_mission(), attempt=_attempt(), approval=_approval())
        self.assertEqual(receipt.mission_id, "m1")
        self.assertEqual(receipt.proposal_digest, "digest-1")
        self.assertEqual(receipt.approval_action_id, "act_1")
        self.assertEqual(receipt.execution_id, "exec_1")
        self.assertEqual(receipt.verdict, "met")
        self.assertEqual(receipt.outcome, "recovered")
        self.assertEqual(receipt.fault, "process_exited")
        self.assertEqual((receipt.repairs_spent, receipt.repairs_ceiling), (1, 3))
        self.assertEqual(validate(receipt).ok, True)

    def test_the_receipt_records_the_independent_observation_not_the_execution(self) -> None:
        receipt = build(mission=_mission(), attempt=_attempt(), approval=_approval())
        self.assertEqual(receipt.before.get("verdict"), "violated")
        self.assertEqual(receipt.after.get("verdict"), "met")
        self.assertNotIn("success", str(receipt.as_dict().get("outcome")))

    def test_a_met_repair_names_its_resource_and_never_claims_the_others(self) -> None:
        # Direct repair is claimed only for the resource the action touched and only
        # when the after-observation says it holds. The mission's other resources are
        # listed as NOT OBSERVED -- the receipt must not imply they repaired themselves.
        mission = _mission(resources=("svc-api", "svc-web", "svc-db"))
        receipt = build(mission=mission, attempt=_attempt(resource="svc-api"),
                        approval=_approval(resource="svc-api"))
        self.assertEqual(receipt.directly_repaired, ("svc-api",))
        self.assertEqual(receipt.restored_indirectly, ())
        self.assertEqual(set(receipt.not_observed), {"svc-web", "svc-db"})

    def test_a_failed_repair_claims_no_direct_repair(self) -> None:
        # The after-observation contradicts success, so nothing is claimed as repaired.
        receipt = build(
            mission=_mission(),
            attempt=_attempt(state="failed", after={"verdict": "violated"}),
            approval=_approval(),
        )
        self.assertEqual(receipt.directly_repaired, ())
        self.assertEqual(receipt.restored_indirectly, ())

    def test_editing_a_receipt_breaks_it(self) -> None:
        receipt = build(mission=_mission(), attempt=_attempt(), approval=_approval())
        tampered = RecoveryReceipt(**{**receipt.as_dict(), "verdict": "met", "outcome": "recovered",
                                      "proposal_digest": "digest-elsewhere"})
        verdict = validate(tampered)
        self.assertFalse(verdict.ok)
        self.assertIn("modified", verdict.reason)

    def test_a_different_proposal_is_caught_by_the_expected_digest(self) -> None:
        receipt = build(mission=_mission(), attempt=_attempt(), approval=_approval())
        verdict = validate(receipt, expect_digest="someone-elses-digest")
        self.assertFalse(verdict.ok)
        self.assertIn("different proposal", verdict.reason)

    def test_a_different_mission_is_caught(self) -> None:
        receipt = build(mission=_mission(), attempt=_attempt(), approval=_approval())
        verdict = validate(receipt, expect_mission="m2")
        self.assertFalse(verdict.ok)

    def test_a_preauthorised_repair_records_a_missing_approval_honestly(self) -> None:
        receipt = build(mission=_mission(), attempt=_attempt(), approval=None)
        self.assertEqual(receipt.approval_id, "", "no approval happened and none is invented")
        self.assertEqual(validate(receipt).ok, True)


class TestASettledReceiptBecomesEvidenceInTheChain(unittest.TestCase):
    """A receipt that only exists when the GET route rebuilds it is not evidence.

    These cases record the receipt into the audit chain at the moment an attempt settles,
    and hold shut the ways that could go wrong: recording it twice, recording it from an
    attempt that establishes nothing, or letting a recording failure undo a repair that
    already landed.
    """

    def setUp(self) -> None:
        self.dir = tempfile.mkdtemp(prefix="receipt-")
        self.store = MissionStore(str(Path(self.dir, "m.db")))
        self.audit = AuditLog()
        self.mission = Mission(
            mission_id="m1", objective="keep the api up", actor_id="u1", project_id="p1",
            device_id="laptop-1", state=Lifecycle.ACTIVE,
            recovery=RecoveryPolicy.APPROVAL_REQUIRED, max_repairs=3, repairs=1,
            resources=("svc-api",),
        )
        self.store.save_mission(self.mission, next_observation_at=900.0)
        self.store.link_action(
            "act_1", "m1", Proposal(
                proposal_id="prop_1", mission_id="m1", action_type="device.server.start",
                parameters={"name": "api"}, resource="svc-api", device_id="laptop-1",
            ).digest, now=1.0, action_type="device.server.start", parameters={"name": "api"},
        )

    def tearDown(self) -> None:
        self.store.close()

    def _settled_attempt(self, *, after: dict | None = None) -> dict:
        record = RecoveryAttempt(
            attempt_id="rec_1",
            proposal=Proposal(
                proposal_id="prop_1", mission_id="m1", action_type="device.server.start",
                parameters={"name": "api"}, resource="svc-api", device_id="laptop-1",
                fault="process_exited", incident="inc_1", created_at=1.0,
            ),
            state=RecoveryState.DISPATCHING, action_id="act_1", execution_id="exec_1",
            before={"verdict": "violated"}, created_at=1.0, updated_at=1.0,
        )
        self.store.save_attempt(record)
        self.store.settle_attempt(
            "rec_1", state=RecoveryState.RECOVERED.value, detail="recovered",
            now=2.0, after=after if after is not None else {
                "verdict": "met", "evidence": ["execution:exec_2"],
            },
        )
        return next(row for row in self.store.attempts_for("m1")
                    if row["attempt_id"] == "rec_1")

    def test_a_settled_attempt_appends_one_receipt_entry(self) -> None:
        attempt = self._settled_attempt()
        receipt_id = record_settled_receipt(
            self.store, audit=self.audit, mission=self.mission, attempt=attempt,
        )
        self.assertTrue(receipt_id.startswith("rr_"))
        entries = [record for record in self.audit.records if record.kind == "receipt"]
        self.assertEqual(len(entries), 1)
        payload = entries[0].payload
        self.assertEqual(payload["event_type"], "recovery.receipt")
        self.assertEqual(payload["receipt_schema_version"], RECOVERY_RECEIPT_VERSION)
        self.assertEqual(payload["receipt"]["receipt_id"], receipt_id)
        self.assertEqual(payload["receipt"]["verdict"], "met")
        self.assertEqual(payload["receipt"]["outcome"], "recovered")
        self.assertEqual(entries[0].subject, receipt_id)
        self.assertEqual(entries[0].result, "recovered")
        # The stored receipt still validates, so the chain entry is real evidence.
        self.assertTrue(validate(RecoveryReceipt.from_dict(payload["receipt"])).ok)

    def test_recording_the_same_attempt_twice_appends_exactly_one_entry(self) -> None:
        attempt = self._settled_attempt()
        first = record_settled_receipt(
            self.store, audit=self.audit, mission=self.mission, attempt=attempt,
        )
        second = record_settled_receipt(
            self.store, audit=self.audit, mission=self.mission, attempt=attempt,
        )
        self.assertEqual(first, second, "the same attempt yields the same receipt id")
        entries = [record for record in self.audit.records if record.kind == "receipt"]
        self.assertEqual(len(entries), 1, "a re-settled attempt must not duplicate evidence")

    def test_an_attempt_with_no_after_observation_appends_nothing_and_does_not_raise(
        self,
    ) -> None:
        attempt = self._settled_attempt(after={})
        receipt_id = record_settled_receipt(
            self.store, audit=self.audit, mission=self.mission, attempt=attempt,
        )
        self.assertEqual(receipt_id, "")
        self.assertEqual(
            [record for record in self.audit.records if record.kind == "receipt"], [],
            "an unattributable attempt gets no receipt, which is correct, not a failure",
        )


class TestTheReconcilerLeavesEvidenceBehind(unittest.TestCase):
    """The receipts only the GET route could build were the whole of the evidence.

    The reconciler is where an attempt becomes settled, so it is where the receipt has
    to be written. Without a chain to write into nothing is recorded, and the existing
    behaviour is unchanged.
    """

    def setUp(self) -> None:
        self.dir = tempfile.mkdtemp(prefix="reconcile-receipt-")
        self.store = MissionStore(str(Path(self.dir, "m.db")))
        self.audit = AuditLog()
        self.mission = Mission(
            mission_id="m1", objective="keep the api up", state=Lifecycle.ACTIVE,
            recovery=RecoveryPolicy.APPROVAL_REQUIRED, max_repairs=2, repairs=1,
            resources=("svc-api",), device_id="laptop-1",
        )
        self.store.save_mission(self.mission, next_observation_at=900.0)
        self.store.save_attempt(RecoveryAttempt(
            attempt_id="rec_1",
            proposal=Proposal(
                proposal_id="prop_1", mission_id="m1", action_type="device.server.start",
                parameters={"name": "api"}, resource="svc-api", device_id="laptop-1",
            ),
            state=RecoveryState.DISPATCHING, action_id="act_1", execution_id="exec_1",
            created_at=1.0, updated_at=1.0,
        ))

    def tearDown(self) -> None:
        self.store.close()

    def _observer(self, verdict: Verdict):
        async def observer(mission: Mission) -> ObservationResult:
            return ObservationResult(verdict, evidence=("execution:exec_1",))
        return observer

    def test_a_reconciled_attempt_leaves_its_receipt_in_the_chain(self) -> None:
        asyncio.run(reconcile_attempts(
            self.store, observer=self._observer(Verdict.MET), audit=self.audit,
        ))
        entries = [record for record in self.audit.records if record.kind == "receipt"]
        self.assertEqual(len(entries), 1, "the settled attempt left one receipt behind")
        payload = entries[0].payload
        self.assertEqual(payload["event_type"], "recovery.receipt")
        self.assertEqual(payload["receipt"]["outcome"], "recovered")
        self.assertEqual(payload["receipt"]["verdict"], "met")
        self.assertEqual(payload["receipt"]["mission_id"], "m1")

    def test_without_a_chain_nothing_is_recorded_and_nothing_breaks(self) -> None:
        summary = asyncio.run(reconcile_attempts(
            self.store, observer=self._observer(Verdict.MET),
        ))
        self.assertEqual(summary["recovered"], 1)
        self.assertEqual(
            [record for record in self.audit.records if record.kind == "receipt"], [],
        )


class TestAReceiptIsNotIssuedFromNothing(unittest.TestCase):
    def test_an_unsettled_attempt_is_refused(self) -> None:
        with self.assertRaises(MissingRecord) as caught:
            build(mission=_mission(), attempt=_attempt(state="dispatching"))
        self.assertIn("not settled", str(caught.exception))

    def test_a_recovered_attempt_with_no_after_observation_is_refused(self) -> None:
        with self.assertRaises(MissingRecord) as caught:
            build(mission=_mission(), attempt=_attempt(after={}))
        self.assertIn("after-observation", str(caught.exception))

    def test_an_attempt_with_no_proposal_digest_is_refused(self) -> None:
        with self.assertRaises(MissingRecord) as caught:
            build(mission=_mission(), attempt=_attempt(proposal_digest=""))
        self.assertIn("proposal digest", str(caught.exception))

    def test_an_unknown_version_is_not_validated(self) -> None:
        receipt = build(mission=_mission(), attempt=_attempt(), approval=_approval())
        future = RecoveryReceipt(**{**receipt.as_dict(), "version": RECOVERY_RECEIPT_VERSION + 1})
        verdict = validate(future)
        self.assertFalse(verdict.ok)
        self.assertIn("version", verdict.reason)

    def test_a_signatureless_receipt_is_refused(self) -> None:
        receipt = build(mission=_mission(), attempt=_attempt(), approval=_approval())
        unsigned = RecoveryReceipt(**{**receipt.as_dict(), "signature": ""})
        self.assertFalse(validate(unsigned).ok)


if __name__ == "__main__":
    unittest.main()