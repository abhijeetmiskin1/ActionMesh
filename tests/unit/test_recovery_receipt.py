"""Recovery receipts — what a receipt binds, and when one must not be issued.

The important cases are the refusals. A receipt issued from an attempt with no
after-observation would look like evidence that an independent reading confirmed the
repair, when no reading happened. So a hollow attempt must produce a reason, never a
receipt, and every field a receipt claims must come from a record that exists.
"""

from __future__ import annotations

import unittest

from actionmesh.core.audit.recovery_receipt import (
    RECOVERY_RECEIPT_VERSION,
    MissingRecord,
    RecoveryReceipt,
    build,
    validate,
)
from actionmesh.voiceos.continuum_mission import Lifecycle, Mission, RecoveryPolicy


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