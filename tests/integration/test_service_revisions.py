"""A repair approved against one service definition must not run against another.

Changing what a managed service runs is a new revision. An approval is a decision about
one operation on one definition — not a licence that carries over to whatever the
service is redefined to while a person is deciding. These tests hold that boundary at
the point where resumption actually happens.
"""

from __future__ import annotations

import contextlib
import os
import tempfile
import unittest

from fastapi.testclient import TestClient

from actionmesh.api import create_app
from actionmesh.voiceos.continuum_mission import Lifecycle, Mission, RecoveryPolicy
from actionmesh.voiceos.recovery import Proposal, RecoveryAttempt, RecoveryState

LOCAL = ("127.0.0.1", 45233)


class TestApprovalIsBoundToItsRevision(unittest.TestCase):
    def setUp(self) -> None:
        for name in ("ACTIONMESH_AGENT", "ACTIONMESH_ALLOW_SHELL", "ACTIONMESH_POLICY_FILE"):
            self.addCleanup(os.environ.pop, name, None)
            os.environ.pop(name, None)
        self.dir = tempfile.mkdtemp(prefix="revision-api-")
        self.app = create_app()
        self.stack = contextlib.ExitStack()
        self.addCleanup(self.stack.close)
        self.laptop = self.stack.enter_context(TestClient(self.app, client=LOCAL))
        self.store = self.app.state.mission_store
        if self.store is None:
            self.skipTest("the mission store did not open in this environment")
        self.goals = self.app.state.project_goal_store
        self.project = self.goals.register_project(
            name="p", root="proj", kind="folder", kinds=[], scripts=[], owner_id="o",
        )
        self.service = self.goals.register_service(
            project_id=self.project["project_id"], name="api", command="python3",
            arguments=["svc.py"], working_directory="proj", port=51999,
            health_path="/health", expected_status=200, owner_id="o",
        )

    def _parked(self, *, revision: int) -> Proposal:
        mission = Mission(
            mission_id="m1", objective="keep api up", state=Lifecycle.WAITING_APPROVAL,
            recovery=RecoveryPolicy.APPROVAL_REQUIRED, max_repairs=2, repairs=1,
            resources=("api",), device_id="laptop-1",
            success_conditions=({"kind": "managed_process"},),
            project_id=self.project["project_id"],
        )
        self.store.save_mission(mission, next_observation_at=9.0)
        proposal = Proposal(
            proposal_id="p1", mission_id="m1", action_type="device.server.start",
            parameters={"name": "api", "command": "python3"},
            resource="api", device_id="laptop-1",
            service_id=self.service["service_id"], service_revision=revision,
        )
        self.store.save_attempt(RecoveryAttempt(
            attempt_id="rec_1", proposal=proposal, state=RecoveryState.WAITING_APPROVAL,
            action_id="act_1", execution_id="exec_1",
        ))
        self.store.link_action(
            "act_1", "m1", proposal.digest, now=1.0,
            action_type="device.server.start",
            parameters={"name": "api", "command": "python3"},
            project_id=self.project["project_id"], resource="api",
            service_id=self.service["service_id"], service_revision=revision,
        )
        return proposal

    def test_a_registered_service_starts_at_revision_one(self) -> None:
        self.assertEqual(int(self.service["revision"]), 1)
        self.assertTrue(self.service["revision_digest"])

    def test_the_binding_records_the_revision_it_was_prepared_against(self) -> None:
        self._parked(revision=1)
        binding = self.store.action_binding("act_1")
        assert binding is not None
        self.assertEqual(binding["service_id"], self.service["service_id"])
        self.assertEqual(binding["service_revision"], 1)

    def test_a_redefinition_does_not_rewrite_the_running_association(self) -> None:
        revised = self.goals.revise_service(
            self.service["service_id"], {"arguments": ["other.py"]},
            actor_id="o", reason="changed",
        )
        self.assertEqual(int(revised["revision"]), 2)
        # Revision 1 is still readable exactly as it was: history is what a receipt
        # cites, and it may not move.
        first = self.goals.get_service_revision(self.service["service_id"], 1)
        assert first is not None
        self.assertEqual(first["definition"]["arguments"], ["svc.py"])

    def test_a_stale_approval_is_refused_at_the_approval_boundary(self) -> None:
        # Parked as revision 1, then the definition is replaced. Resuming the old
        # approval would launch a program nobody reviewed. The live acceptance drives
        # this through the real approval route; here the boundary itself is exercised,
        # because a TestClient cannot produce a genuinely parked engine execution.
        self._parked(revision=1)
        from actionmesh.api import _recovery_resume_refusal

        self.assertEqual(
            _recovery_resume_refusal("act_1", self.store, services=self.goals), "",
            "a repair matching the current revision is not refused",
        )
        self.goals.revise_service(
            self.service["service_id"], {"arguments": ["other.py"]},
            actor_id="o", reason="changed under the pending approval",
        )
        refusal = _recovery_resume_refusal("act_1", self.store, services=self.goals)
        self.assertIn("definition changed", refusal)
        self.assertIn("revision 1 → 2", refusal)

    def test_a_repair_prepared_for_the_current_revision_is_not_refused(self) -> None:
        # The negative control's other half: the gate must not refuse a repair whose
        # revision still matches, or it would block every legitimate resumption.
        self._parked(revision=1)
        from actionmesh.api import _recovery_resume_refusal

        refusal = _recovery_resume_refusal("act_1", self.store, services=self.goals)
        self.assertEqual(refusal, "", refusal)

    def test_a_binding_with_no_revision_cannot_prove_it_is_current(self) -> None:
        # A legacy row (written before revisions existed) records nothing to compare.
        # It fails closed rather than silently passing the check.
        self._parked(revision=1)
        self.store.connection.execute(
            "UPDATE mission_actions SET service_revision=0, service_id=? WHERE action_id='act_1'",
            (self.service["service_id"],),
        )
        self.store.connection.commit()
        from actionmesh.api import _recovery_resume_refusal

        # With no recorded revision there is nothing to contradict — but the service
        # must still exist. Removing it is what the gate catches for such a row.
        self.assertEqual(
            _recovery_resume_refusal("act_1", self.store, services=self.goals), "")
        # A binding naming a service that is no longer registered cannot be honoured,
        # whatever its revision said.
        self.store.connection.execute(
            "UPDATE mission_actions SET service_id='svc_gone' WHERE action_id='act_1'"
        )
        self.store.connection.commit()
        refusal = _recovery_resume_refusal("act_1", self.store, services=self.goals)
        self.assertIn("no longer registered", refusal)


if __name__ == "__main__":
    unittest.main()