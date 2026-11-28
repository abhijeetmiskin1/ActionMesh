"""Execution receipts — integrity and identity binding.

A receipt that only proved its own integrity would be decorative. These tests are
mostly about the two ways a receipt can be *misused*: re-attributing a result to
another device, and changing the result while keeping a plausible summary.
"""

from __future__ import annotations

import unittest

from actionmesh.core.audit.receipt import (
    RECEIPT_VERSION,
    Receipt,
    issue,
    result_digest,
    sign,
    validate,
)

RESULT = {"fields": {"app": "Calculator"}, "status": "ok"}


def _receipt(**overrides):
    options = {
        "execution_id": "exec_1",
        "device_id": "laptop-1",
        "action_type": "device.app.launch_native",
        "state": "success",
        "result": RESULT,
        "issued_at": "2026-11-28T10:00:00Z",
        "device_name": "This laptop",
    }
    options.update(overrides)
    return issue(**options)


class TestIntegrity(unittest.TestCase):
    def test_a_fresh_receipt_validates(self) -> None:
        self.assertTrue(validate(_receipt()).ok)

    def test_a_changed_state_breaks_the_signature(self) -> None:
        receipt = _receipt()
        tampered = Receipt(
            **{**receipt.__dict__, "state": "failed"}
        )
        self.assertFalse(validate(tampered).ok)

    def test_a_changed_digest_breaks_the_signature(self) -> None:
        receipt = _receipt()
        tampered = Receipt(
            **{**receipt.__dict__, "result_digest": result_digest({"something": "else"})}
        )
        verdict = validate(tampered)
        self.assertFalse(verdict.ok)
        self.assertIn("modified", verdict.reason)

    def test_a_receipt_with_no_signature_is_refused(self) -> None:
        receipt = _receipt()
        bare = Receipt(**{**receipt.__dict__, "signature": ""})
        self.assertFalse(validate(bare).ok)

    def test_an_unknown_version_is_refused(self) -> None:
        receipt = _receipt()
        future = Receipt(**{**receipt.__dict__, "version": RECEIPT_VERSION + 1})
        verdict = validate(future)
        self.assertFalse(verdict.ok)
        self.assertIn("version", verdict.reason)


class TestIdentityBinding(unittest.TestCase):
    def test_a_result_cannot_be_re_attributed_to_another_device(self) -> None:
        # The receipt was issued for laptop-1. Presenting it as laptop-2's work must
        # fail even though the receipt itself is internally intact.
        verdict = validate(_receipt(), expect_device_id="laptop-2")
        self.assertFalse(verdict.ok)
        self.assertIn("laptop-1", verdict.reason)

    def test_a_forged_device_also_breaks_the_signature(self) -> None:
        receipt = _receipt()
        forged = Receipt(**{**receipt.__dict__, "device_id": "laptop-2"})
        self.assertFalse(validate(forged).ok, "editing the device invalidates the receipt")

    def test_the_matching_device_validates(self) -> None:
        self.assertTrue(validate(_receipt(), expect_device_id="laptop-1").ok)


class TestResultBinding(unittest.TestCase):
    def test_the_original_result_matches(self) -> None:
        self.assertTrue(validate(_receipt(), result=RESULT).ok)

    def test_an_edited_result_is_caught_even_when_plausible(self) -> None:
        edited = {"fields": {"app": "Calculator"}, "status": "ok", "extra": "smuggled"}
        verdict = validate(_receipt(), result=edited)
        self.assertFalse(verdict.ok)
        self.assertIn("digest", verdict.reason)

    def test_key_order_does_not_change_the_digest(self) -> None:
        a = {"a": 1, "b": 2}
        b = {"b": 2, "a": 1}
        self.assertEqual(result_digest(a), result_digest(b))


class TestItMakesNoVerificationClaim(unittest.TestCase):
    def test_a_receipt_does_not_say_verified(self) -> None:
        # The receipt states what was returned. A field that read as "verified" would
        # be the executor certifying its own work.
        out = _receipt().as_dict()
        for forbidden in ("verified", "verification", "success_confirmed"):
            self.assertNotIn(forbidden, out)

    def test_signing_is_deterministic(self) -> None:
        receipt = _receipt()
        self.assertEqual(sign(receipt), sign(receipt))


if __name__ == "__main__":
    unittest.main()


class TestOnlyRealExecutionsGetReceipts(unittest.TestCase):
    """A receipt attests a result a device actually produced.

    A denied or refused step names an execution id but has no record; issuing a receipt
    for it would attest an empty result, which is worse than no receipt.
    """

    def test_no_record_means_no_receipt(self) -> None:
        from fastapi.testclient import TestClient

        from actionmesh.api import create_app

        app = create_app()
        client = TestClient(app, client=("127.0.0.1", 45123))  # type: ignore[arg-type]
        client.post("/voiceos/messages", json={"text": "send a message", "actor": {"id": "r1"}})
        client.post("/voiceos/messages", json={"text": "mom", "actor": {"id": "r1"}})
        sid = client.post(
            "/voiceos/messages", json={"text": "running late", "actor": {"id": "r1"}}
        ).json()["session_id"]
        client.post(f"/voiceos/sessions/{sid}/run", json={"actor": {"id": "r1"}, "policy": {}})
        session = client.get(f"/voiceos/sessions/{sid}").json()
        step = session["steps"][0]
        record = app.state.engine.record(step["execution_id"])
        self.assertEqual(
            bool(session["receipts"]), record is not None,
            "a receipt exists exactly when a record does",
        )
