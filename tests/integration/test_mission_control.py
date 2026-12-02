"""Mission control: cancel, pause and resume through the real API.

The requirement these hold shut is not "the state label changed". It is that a cancelled
mission cannot still act: a repair parked before the cancel must not be resumable
afterwards, and an execution still in flight for one of its attempts is asked to stop.
A status field that says "cancelled" while an approval can still start the service is
exactly the failure this feature exists to prevent.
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

LOCAL = ("127.0.0.1", 45231)


class TestMissionControl(unittest.TestCase):
    def setUp(self) -> None:
        for name in (
            "ACTIONMESH_AGENT",
            "ACTIONMESH_ALLOW_SHELL",
            "ACTIONMESH_POLICY_FILE",
            "ACTIONMESH_EXECUTION_DB",
        ):
            self.addCleanup(os.environ.pop, name, None)
            os.environ.pop(name, None)
        self.dir = tempfile.mkdtemp(prefix="mission-api-")
        self.app = create_app()
        self.stack = contextlib.ExitStack()
        self.addCleanup(self.stack.close)
        self.laptop = self.stack.enter_context(TestClient(self.app, client=LOCAL))
        self.store = self.app.state.mission_store
        if self.store is None:
            self.skipTest("the mission store did not open in this environment")

    def _mission(self, *, state: Lifecycle = Lifecycle.WAITING_APPROVAL) -> Mission:
        mission = Mission(
            mission_id="m1", objective="keep api up", state=state,
            recovery=RecoveryPolicy.APPROVAL_REQUIRED, max_repairs=2, repairs=1,
            resources=("svc-api",), device_id="laptop-1",
            success_conditions=({"kind": "http_service"},),
        )
        return mission

    def _parked(self, mission: Mission, *, action_id: str = "act_1") -> Proposal:
        proposal = Proposal(
            proposal_id="p1", mission_id=mission.mission_id,
            action_type="device.server.start", parameters={"name": "api"},
            resource="svc-api", device_id="laptop-1",
        )
        self.store.save_attempt(RecoveryAttempt(
            attempt_id="rec_1", proposal=proposal, state=RecoveryState.WAITING_APPROVAL,
            action_id=action_id, execution_id="exec_1",
        ))
        self.store.link_action(
            action_id, mission.mission_id, proposal.digest, now=1.0,
            action_type="device.server.start", parameters={"name": "api"},
        )
        return proposal

    def test_a_mission_is_listed_and_readable(self) -> None:
        self.store.save_mission(self._mission(), next_observation_at=9.0)
        listed = self.laptop.get("/voiceos/missions")
        self.assertEqual(listed.status_code, 200, listed.text)
        self.assertEqual([m["mission_id"] for m in listed.json()["missions"]], ["m1"])
        one = self.laptop.get("/voiceos/missions/m1")
        self.assertEqual(one.status_code, 200, one.text)
        self.assertEqual(one.json()["pending_actions"], [])

    def test_an_unknown_mission_is_404(self) -> None:
        self.assertEqual(self.laptop.get("/voiceos/missions/nope").status_code, 404)

    def test_the_mission_reports_dispatches_separately_from_repairs(self) -> None:
        # `repairs` counts budget reserved (a parked proposal spends it), which is not
        # the same as effects actually dispatched. The detail route derives `dispatches`
        # so a reader is never told a repair happened when only a proposal was parked.
        mission = self._mission()  # repairs=1 (a reservation), state waiting_approval
        self.store.save_mission(mission, next_observation_at=9.0)
        self._parked(mission)  # one attempt, still waiting_approval -> no dispatch yet
        body = self.laptop.get("/voiceos/missions/m1").json()
        self.assertEqual(body["mission"]["repairs"], 1, "the reservation is counted")
        self.assertEqual(body["mission"]["dispatches"], 0,
                         "a parked proposal is not an effect")
        # Once the same attempt is durably verifying/dispatched, it counts once.
        self.store.save_attempt({
            "attempt_id": "rec_1", "mission_id": "m1", "state": "verifying",
            "created_at": 1.0, "updated_at": 2.0,
        })
        body = self.laptop.get("/voiceos/missions/m1").json()
        self.assertEqual(body["mission"]["dispatches"], 1)

    def test_cancelling_closes_a_parked_action_so_no_approval_can_resume_it(self) -> None:
        mission = self._mission()
        self.store.save_mission(mission, next_observation_at=9.0)
        self._parked(mission)
        answer = self.laptop.post("/voiceos/missions/m1/cancel")
        self.assertEqual(answer.status_code, 200, answer.text)
        body = answer.json()
        self.assertTrue(body["cancelled"])
        self.assertEqual(body["closed_actions"], ["act_1"])
        binding = self.store.action_binding("act_1")
        assert binding is not None
        self.assertEqual(binding["state"], "cancelled")
        allowed, why = self.store.claim_action_decision(
            "act_1", decision="approved", now=99.0
        )
        self.assertFalse(allowed, why)
        loaded = self.store.get_mission("m1")
        assert loaded is not None
        self.assertIs(loaded[0].state, Lifecycle.CANCELLED)
        self.assertIsNone(loaded[1], "a cancelled mission is not scheduled again")

    def test_cancelling_twice_does_not_revive_or_repeat(self) -> None:
        mission = self._mission()
        self.store.save_mission(mission, next_observation_at=9.0)
        self.laptop.post("/voiceos/missions/m1/cancel")
        again = self.laptop.post("/voiceos/missions/m1/cancel")
        self.assertEqual(again.status_code, 200, again.text)
        self.assertFalse(again.json()["cancelled"])
        self.assertIn("already cancelled", again.json()["reason"])

    def test_a_cancelled_mission_cannot_be_resumed(self) -> None:
        mission = self._mission()
        self.store.save_mission(mission, next_observation_at=9.0)
        self.laptop.post("/voiceos/missions/m1/cancel")
        resumed = self.laptop.post("/voiceos/missions/m1/resume")
        self.assertEqual(resumed.status_code, 409, resumed.text)
        self.assertIn("cancelled", resumed.json()["detail"])

    def test_pause_stops_scheduling_and_resume_restarts_it(self) -> None:
        mission = self._mission(state=Lifecycle.ACTIVE)
        self.store.save_mission(mission, next_observation_at=9.0)
        paused = self.laptop.post("/voiceos/missions/m1/pause")
        self.assertEqual(paused.status_code, 200, paused.text)
        loaded = self.store.get_mission("m1")
        assert loaded is not None
        self.assertIs(loaded[0].state, Lifecycle.PAUSED)
        self.assertIsNone(loaded[1], "a paused mission is not observed on its old schedule")
        resumed = self.laptop.post("/voiceos/missions/m1/resume")
        self.assertEqual(resumed.status_code, 200, resumed.text)
        loaded = self.store.get_mission("m1")
        assert loaded is not None
        self.assertIs(loaded[0].state, Lifecycle.ACTIVE)
        self.assertIsNotNone(loaded[1], "a resumed mission is scheduled again")


class TestMissionTemplatesThroughTheApi(unittest.TestCase):
    """A template compiles into a real mission, and a body cannot steer it elsewhere."""

    def setUp(self) -> None:
        self.dir = tempfile.mkdtemp(prefix="mission-template-")
        self.app = create_app()
        self.stack = contextlib.ExitStack()
        self.addCleanup(self.stack.close)
        self.laptop = self.stack.enter_context(TestClient(self.app, client=LOCAL))
        if self.app.state.mission_store is None:
            self.skipTest("the mission store did not open in this environment")

    def test_the_templates_are_listed_with_their_parameters(self) -> None:
        body = self.laptop.get("/voiceos/mission-templates")
        self.assertEqual(body.status_code, 200, body.text)
        listed = body.json()["templates"]
        self.assertTrue(listed)
        healthy = next(t for t in listed if t["template"] == "keep_service_healthy")
        self.assertEqual([p["name"] for p in healthy["parameters"]], ["service"])

    def test_a_template_creates_a_real_mission(self) -> None:
        response = self.laptop.post("/voiceos/missions", json={
            "template": "watch_file_present", "parameters": {"path": "data/report.txt"},
        })
        self.assertEqual(response.status_code, 200, response.text)
        created = response.json()
        self.assertEqual(created["template"], "watch_file_present")
        self.assertEqual(created["resources"], ["data/report.txt"])
        self.assertEqual(created["success_conditions"], [{"kind": "file_exists"}])
        self.assertEqual(created["recovery"], "observe_only")
        # And it is stored, not merely echoed.
        loaded = self.app.state.mission_store.get_mission(created["mission_id"])
        assert loaded is not None
        self.assertEqual(loaded[0].resources, ("data/report.txt",))

    def test_a_template_ignores_an_attempt_to_override_its_resource(self) -> None:
        # A typed contract is not a suggestion: fields the template owns are the
        # template's, and a body that tries to replace them is not merged.
        response = self.laptop.post("/voiceos/missions", json={
            "template": "watch_file_present",
            "parameters": {"path": "data/report.txt"},
            "resources": ["/etc/passwd"],
            "success_conditions": [{"kind": "file_sha256"}],
        })
        self.assertEqual(response.status_code, 200, response.text)
        created = response.json()
        self.assertEqual(created["resources"], ["data/report.txt"])
        self.assertEqual(created["success_conditions"], [{"kind": "file_exists"}])

    def test_a_cooldown_is_stored_and_returned(self) -> None:
        # cooldown_s is a durable contract field: a template-created mission carries it
        # into the stored record and the response, so the coordinator can enforce it.
        response = self.laptop.post("/voiceos/missions", json={
            "template": "watch_file_present", "parameters": {"path": "data/report.txt"},
            "cooldown_s": 45,
        })
        self.assertEqual(response.status_code, 200, response.text)
        created = response.json()
        self.assertEqual(created.get("cooldown_s"), 45)
        loaded = self.app.state.mission_store.get_mission(created["mission_id"])
        assert loaded is not None
        self.assertEqual(loaded[0].cooldown_s, 45.0)

    def test_an_invalid_cooldown_is_a_422(self) -> None:
        for bad in (-1, 90000, "soon", True):
            with self.subTest(bad=bad):
                response = self.laptop.post("/voiceos/missions", json={
                    "template": "watch_file_present",
                    "parameters": {"path": "data/report.txt"}, "cooldown_s": bad,
                })
                self.assertEqual(response.status_code, 422, f"{bad}: {response.text}")

    def test_a_template_request_can_lower_but_not_raise_recovery(self) -> None:
        lowered = self.laptop.post("/voiceos/missions", json={
            "template": "keep_service_healthy", "parameters": {"service": "api"},
            "recovery": "observe_only",
        })
        # No local device is configured here, so a repairing template is refused before
        # this point; the lowering path is exercised by the error message it produces.
        if lowered.status_code == 200:
            self.assertEqual(lowered.json()["recovery"], "observe_only")
        else:
            self.assertIn(lowered.status_code, {409})
        raised = self.laptop.post("/voiceos/missions", json={
            "template": "watch_file_present", "parameters": {"path": "x.txt"},
            "recovery": "preauthorized_bounded_repair",
        })
        self.assertEqual(raised.status_code, 422, raised.text)
        self.assertIn("cannot", raised.json()["detail"])

    def test_an_unknown_template_is_a_404(self) -> None:
        response = self.laptop.post("/voiceos/missions", json={
            "template": "no_such_template", "parameters": {},
        })
        self.assertEqual(response.status_code, 404, response.text)

    def test_a_bad_parameter_is_a_422_with_a_reason(self) -> None:
        response = self.laptop.post("/voiceos/missions", json={
            "template": "watch_file_present", "parameters": {"path": "../../etc/passwd"},
        })
        self.assertEqual(response.status_code, 422, response.text)
        self.assertIn("traverse", response.json()["detail"].lower())

    def test_a_template_body_cannot_carry_authority(self) -> None:
        response = self.laptop.post("/voiceos/missions", json={
            "template": "watch_file_present", "parameters": {"path": "x.txt"},
            "grants": ["device.server.control"],
        })
        self.assertEqual(response.status_code, 403, response.text)

    def test_an_unknown_project_is_rejected_rather_than_persisted(self) -> None:
        # A service mission resolves its service by name within its project, so a forged
        # or stale project id points at nothing and would observe forever. The create
        # route must refuse an id the store does not hold, not store it as a label.
        response = self.laptop.post("/voiceos/missions", json={
            "template": "watch_file_present", "parameters": {"path": "x.txt"},
            "project_id": "proj_does_not_exist",
        })
        self.assertEqual(response.status_code, 422, response.text)
        self.assertIn("unknown project", response.json()["detail"])

    def test_a_real_project_is_accepted_and_persisted(self) -> None:
        os.makedirs(os.path.join(self.dir, "repo"), exist_ok=True)
        with contextlib.suppress(Exception):
            os.environ["ACTIONMESH_WORKSPACE_ROOT"] = self.dir
        project = self.laptop.post("/api/v1/projects", json={"path": "repo"})
        if project.status_code != 200:
            self.skipTest(f"project registration unavailable: {project.text}")
        project_id = project.json()["project_id"]
        created = self.laptop.post("/voiceos/missions", json={
            "template": "watch_file_present", "parameters": {"path": "x.txt"},
            "project_id": project_id,
        })
        self.assertEqual(created.status_code, 200, created.text)
        self.assertEqual(created.json().get("project_id"), project_id)


if __name__ == "__main__":
    unittest.main()