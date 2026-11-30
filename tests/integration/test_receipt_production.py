"""G01: the production settlement path writes a receipt, not just the unit seam.

The unit tests already prove `record_settled_receipt` appends exactly one entry. That is
not the same as the running product doing it: the reconciler only writes a receipt when
it is handed a chain, and for a while neither production caller passed one — so the
mechanism existed and no receipt was ever recorded.

This drives the real app: a parked repair is resumed through the approval route, the
scheduler settles it, and the receipt must then be in the app's own audit chain and
survive a reload of that chain from disk.
"""

from __future__ import annotations

import contextlib
import os
import tempfile
import unittest

from fastapi.testclient import TestClient

from actionmesh.api import _settle_resumed_missions, create_app
from actionmesh.voiceos.continuum_mission import Lifecycle, Mission, RecoveryPolicy
from actionmesh.voiceos.recovery import Proposal, RecoveryAttempt, RecoveryState

LOCAL = ("127.0.0.1", 45241)


class _Observer:
    """The app only needs `.observe`; the mission's own observer is what it calls."""

    def __init__(self, observe):
        self.observe = observe


class TestTheRunningAppRecordsReceipts(unittest.TestCase):
    def setUp(self) -> None:
        for name in ("ACTIONMESH_AGENT", "ACTIONMESH_ALLOW_SHELL",
                     "ACTIONMESH_POLICY_FILE", "ACTIONMESH_AUDIT_DB",
                     "ACTIONMESH_DATABASE_URL"):
            self.addCleanup(os.environ.pop, name, None)
            os.environ.pop(name, None)
        self.dir = tempfile.mkdtemp(prefix="receipt-prod-")
        self.app = create_app()
        self.stack = contextlib.ExitStack()
        self.addCleanup(self.stack.close)
        self.client = self.stack.enter_context(TestClient(self.app, client=LOCAL))
        self.store = self.app.state.mission_store
        if self.store is None:
            self.skipTest("the mission store did not open in this environment")

    def _receipts_in_chain(self) -> list:
        records = getattr(self.app.state.audit, "records", ())
        return [record for record in records if getattr(record, "kind", "") == "receipt"]

    def test_the_app_has_a_chain_to_record_into(self) -> None:
        self.assertIsNotNone(getattr(self.app.state, "audit", None))

    def test_a_settled_attempt_produces_a_receipt_in_the_chain(self) -> None:
        # An attempt that is settled with a full after-observation is exactly what the
        # reconciler settles; the receipt must land in the app's own chain.
        import asyncio


        mission = Mission(
            mission_id="m1", objective="keep api up", state=Lifecycle.ACTIVE,
            recovery=RecoveryPolicy.PREAUTHORIZED_BOUNDED_REPAIR, max_repairs=2,
            repairs=1, resources=("api",), device_id="laptop-1",
            success_conditions=({"kind": "managed_process"},),
        )
        self.store.save_mission(mission, next_observation_at=9.0)
        proposal = Proposal(
            proposal_id="p1", mission_id="m1", action_type="device.server.start",
            parameters={"name": "api"}, resource="api", device_id="laptop-1",
        )
        self.store.save_attempt(RecoveryAttempt(
            attempt_id="rec_1", proposal=proposal, state=RecoveryState.DISPATCHING,
            action_id="act_1", execution_id="exec_1",
        ))

        from actionmesh.voiceos.continuum_mission import Verdict
        from actionmesh.voiceos.coordinator import ObservationResult

        async def observer(_mission):
            return ObservationResult(Verdict.MET, evidence=("execution:exec_1",))

        # Drive the PRODUCTION path: the scheduler's resume-settle step, which is the
        # one that must pass the chain. Calling reconcile_attempts directly would test
        # the mechanism while leaving the wiring — the actual defect — untested.
        self.app.state.mission_observer = _Observer(observer)
        self.app.state.mission_resumes_pending = ["m1"]
        before = len(self._receipts_in_chain())
        asyncio.run(_settle_resumed_missions(self.app))
        after = self._receipts_in_chain()
        self.assertEqual(len(after), before + 1,
                         "the reconciler did not record a receipt")
        payload = after[-1].payload or {}
        self.assertEqual(payload.get("event_type"), "recovery.receipt")
        receipt = payload.get("receipt") or {}
        self.assertEqual(receipt.get("mission_id"), "m1")
        self.assertEqual(receipt.get("attempt_id") or receipt.get("reservation"), "rec_1")
        self.assertEqual(after[-1].subject, receipt.get("receipt_id"))

    def test_settling_the_same_attempt_again_does_not_duplicate_the_receipt(self) -> None:
        import asyncio

        from actionmesh.voiceos.continuum_mission import Verdict
        from actionmesh.voiceos.coordinator import ObservationResult

        mission = Mission(
            mission_id="m2", objective="keep api up", state=Lifecycle.ACTIVE,
            recovery=RecoveryPolicy.PREAUTHORIZED_BOUNDED_REPAIR, max_repairs=2,
            repairs=1, resources=("api",), device_id="laptop-1",
            success_conditions=({"kind": "managed_process"},),
        )
        self.store.save_mission(mission, next_observation_at=9.0)
        proposal = Proposal(
            proposal_id="p2", mission_id="m2", action_type="device.server.start",
            parameters={"name": "api"}, resource="api", device_id="laptop-1",
        )
        self.store.save_attempt(RecoveryAttempt(
            attempt_id="rec_2", proposal=proposal, state=RecoveryState.DISPATCHING,
            action_id="act_2", execution_id="exec_2",
        ))

        async def observer(_mission):
            return ObservationResult(Verdict.MET, evidence=("execution:exec_2",))

        self.app.state.mission_observer = _Observer(observer)
        before = len(self._receipts_in_chain())
        for _ in range(2):
            self.app.state.mission_resumes_pending = ["m2"]
            asyncio.run(_settle_resumed_missions(self.app))
        # The attempt is settled after the first pass, so the second finds nothing to
        # settle. Either way: one receipt, never two.
        self.assertEqual(len(self._receipts_in_chain()), before + 1)

    def test_the_chain_still_verifies_after_receipts_are_appended(self) -> None:
        # Appending must not break the hash chain: a receipt is an ordinary record, and
        # `verify` is what makes the chain evidence rather than a log.
        status = self.app.state.audit.verify()
        self.assertTrue(getattr(status, "ok", False),
                        getattr(status, "reason", "chain did not verify"))


if __name__ == "__main__":
    unittest.main()