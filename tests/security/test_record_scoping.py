"""C24/C25: the read surface and the decision surface are as scoped as the stream.

P10 pinned the *event* channel to the authenticated actor. These tests pin the
rest of the surface to the same rule, because a phone that cannot watch another
device's execution but can fetch its record — or read its pending approval, or
cancel it, or **decide it** — has been separated by a curtain rather than a wall.
The decision half matters most: approving is the human-in-the-loop, so who may do
it is the entire guarantee.
"""

from __future__ import annotations

import json
import os
import unittest

from fastapi.testclient import TestClient

from actionmesh.api import create_app
from actionmesh.core.devices import DeviceRegistry
from actionmesh.core.identity import IdentityStore
from actionmesh.protocol.models import DeviceKind

LOCAL = ("127.0.0.1", 45123)
REMOTE = ("192.168.1.50", 55555)


#: Which decision the class under test needs for ``message.send``. A suite about scoping
#: a *parked* record needs `ask`; one about a *finished* run needs `allow`. Chosen by the
#: subclass rather than one file-wide setting, because the subject differs per class.
_DECISION = "ask"


class _TwoDevices(unittest.TestCase):
    """Two paired phones with one execution each, plus the machine's own operator."""

    #: Overridden by a subclass that needs the action to actually run.
    policy_decision = "ask"

    def setUp(self) -> None:
        for name in (
            "ACTIONMESH_API_KEY",
            "ACTIONMESH_ALLOW_REMOTE_PAIRING",
            "ACTIONMESH_SECRET_KEY",
            "ACTIONMESH_SECRET_FILE",
        ):
            self.addCleanup(os.environ.pop, name, None)
            os.environ.pop(name, None)
        # The standing policy, not a body-supplied one, decides whether an action is
        # allowed. These suites are about pairing and record scoping, so the allow-list
        # is deliberately permissive here and the interesting question is who may ask.
        # The decision the class under test needs, written as a real policy file. A
        # suite about scoping a parked record needs `ask`; one about a finished run
        # needs `allow`. A body may not supply this any more.
        import json
        import tempfile
        from pathlib import Path
        policy = Path(tempfile.mkdtemp(prefix="scoping-policy-")) / "policy.json"
        policy.write_text(json.dumps({
            "rules": [{"action": "message.send", "decision": self.policy_decision}],
            "default_decision": "deny",
        }), encoding="utf-8")
        self.addCleanup(os.environ.pop, "ACTIONMESH_POLICY_FILE", None)
        os.environ["ACTIONMESH_POLICY_FILE"] = str(policy)
        self.identities = IdentityStore()
        self.devices = DeviceRegistry(identities=self.identities)
        self.app = create_app(identities=self.identities, devices=self.devices)
        self.local = TestClient(self.app, client=LOCAL)
        self.remote = TestClient(self.app, client=REMOTE)
        self.devices.enroll(
            device_id="laptop-1",
            kind=DeviceKind.LAPTOP,
            name="Laptop",
            platform="linux",
            capabilities=["message.send"],
        )
        self.token_a = self.pair(phone="phone-a", actor="alice")
        self.token_b = self.pair(phone="phone-b", actor="bob")
        self.id_a = self.run_execution(self.token_a, "alice", "hello from alice")
        self.id_b = self.run_execution(self.token_b, "bob", "hello from bob")

    def _use_decision(self, decision: str) -> None:
        """Rewrite the standing policy for the rest of this test.

        A class needs one decision for its setup; a single test inside it may need the
        other. Rebinding the file is the honest way to say so — the route no longer
        accepts a policy from the body, which is the point.
        """
        import json
        import os
        import tempfile
        from pathlib import Path

        policy = Path(tempfile.mkdtemp(prefix="scoping-policy-")) / "policy.json"
        policy.write_text(json.dumps({
            "rules": [{"action": "message.send", "decision": decision}],
            "default_decision": "deny",
        }), encoding="utf-8")
        os.environ["ACTIONMESH_POLICY_FILE"] = str(policy)

    def pair(self, *, phone: str, actor: str) -> str:
        grant = self.local.post(
            "/consents",
            json={
                "actor_id": actor,
                "scope": "device.control",
                "max_risk": "critical",
                "reason": "fixture consent before pairing",
            },
        )
        self.assertEqual(grant.status_code, 200, grant.text)
        code = self.local.post(
            "/pairing/code", json={"device_id": "laptop-1", "max_risk": "high"}
        ).json()["code"]
        response = self.remote.post(
            "/pair", json={"code": code, "device_id": phone, "actor_id": actor}
        )
        self.assertEqual(response.status_code, 200, response.text)
        # The device.control grant was minted only to clear issue()'s ceiling.
        # Withdraw it now: it must not appear in this actor's own /consents
        # listing (TestWriteScoping asserts the exact scope set).
        self.local.delete(f"/consents/device.control?actor_id={actor}")
        return response.json()["token"]

    def bearer(self, token: str) -> dict[str, str]:
        return {"Authorization": f"Bearer {token}"}

    def run_execution(self, token: str, actor: str, message: str) -> str:
        self.local.post(
            "/consents",
            json={"actor_id": actor, "scope": "message.send", "max_risk": "high"},
        )
        response = self.remote.post(
            "/execute",
            headers=self.bearer(token),
            json={
                "graph": {
                    "nodes": [
                        {
                            "node_id": "a1",
                            "action": {
                                "type": "message.send",
                                "parameters": {"message": message},
                            },
                        },
                        {"node_id": "end", "node_type": "end", "depends_on": ["a1"]},
                    ]
                },
            },
        )
        self.assertEqual(response.status_code, 200, response.text)
        return response.json()["execution_id"]


class TestRecordScoping(_TwoDevices):
    # These read a *finished* run, so the action must actually run.
    policy_decision = "allow"

    def test_a_device_sees_only_its_own_executions(self) -> None:
        listed = self.remote.get("/executions", headers=self.bearer(self.token_a)).json()
        ids = [record["execution_id"] for record in listed]
        self.assertIn(self.id_a, ids)
        self.assertNotIn(self.id_b, ids)

    def test_another_device_s_execution_is_not_readable(self) -> None:
        # 404, not 403: confirming that the id exists is already a disclosure.
        response = self.remote.get(
            f"/executions/{self.id_b}", headers=self.bearer(self.token_a)
        )
        self.assertEqual(response.status_code, 404)

    def test_the_machine_operator_still_sees_everything(self) -> None:
        # The loopback operator is the trusted local view; scoping must not narrow it.
        ids = [record["execution_id"] for record in self.local.get("/executions").json()]
        self.assertIn(self.id_a, ids)
        self.assertIn(self.id_b, ids)
        self.assertEqual(self.local.get(f"/executions/{self.id_b}").status_code, 200)

    def test_a_remote_caller_with_no_credential_is_denied(self) -> None:
        for path in ("/executions", f"/executions/{self.id_a}", "/audit", "/approvals"):
            with self.subTest(path=path):
                self.assertEqual(self.remote.get(path).status_code, 401)


class TestCancelAuthorization(_TwoDevices):
    # The setup's runs park under `ask`: one test cancels a run that already finished,
    # another cancels a run still waiting, and both are the subject.
    policy_decision = "ask"

    def test_a_device_cannot_cancel_another_device_s_execution(self) -> None:
        response = self.remote.post(
            f"/executions/{self.id_a}/cancel", headers=self.bearer(self.token_b)
        )
        self.assertEqual(response.status_code, 404)
        record = self.local.get(f"/executions/{self.id_a}").json()
        self.assertNotEqual(record.get("state"), "cancelled")

    def test_cancel_reports_a_request_rather_than_a_result(self) -> None:
        # A cancel is a request, never a result: answering "cancelled" before the owner
        # has stopped is the executor grading its own homework. C35 added the other half
        # of the same honesty -- `id_b` is already finished, so the route reports that the
        # run is over instead of pretending the press did something, and the record keeps
        # the state the executor actually witnessed.
        response = self.remote.post(
            f"/executions/{self.id_b}/cancel", headers=self.bearer(self.token_b)
        )
        self.assertEqual(response.status_code, 200, response.text)
        # Under this class's `ask` policy the setup run is parked, not finished, so a
        # cancel is a request rather than a report that the run is over. The property
        # under test is the same: the answer is never "cancelled" before the owner stops.
        self.assertIn(response.json()["status"], {"requested", "terminal"})
        self.assertNotEqual(response.json()["status"], "cancelled")
        self.assertNotEqual(response.json()["status"], "cancelled")
        record = self.local.get(f"/executions/{self.id_b}").json()
        self.assertNotEqual(record["state"], "cancelled")

    def test_a_cancel_writes_the_flag_the_owner_acts_on(self) -> None:
        # Not "this request set a local variable": the durable record is what any other
        # process reads, which is how a phone's Cancel reaches a run it did not start.
        # The setup's run for alice is already parked under this class's policy, so it
        # is the run to cancel: cancelling a waiting execution is what the flag is for.
        stored = self.local.get(f"/executions/{self.id_a}").json()
        self.assertEqual(stored["state"], "waiting_permission", stored.get("state"))
        parked = {"execution_id": self.id_a}
        answer = self.remote.post(
            f"/executions/{parked['execution_id']}/cancel",
            headers=self.bearer(self.token_a),
        )
        self.assertEqual(answer.status_code, 200, answer.text)
        self.assertEqual(answer.json()["status"], "requested")
        stored = self.local.get(f"/executions/{parked['execution_id']}").json()
        self.assertTrue(stored["cancel_requested"])
        second = self.remote.post(
            f"/executions/{parked['execution_id']}/cancel",
            headers=self.bearer(self.token_a),
        )
        self.assertEqual(second.json()["status"], "already_requested")


class TestApprovalAndAuditScoping(_TwoDevices):
    # The setup's run already parked under `ask`, so its approval is the record this
    # suite scopes. Asking again here would create a second one and the assertion about
    # exactly one pending approval for alice would be measuring the setup as well.
    policy_decision = "ask"

    def test_a_pending_approval_is_invisible_to_another_actor(self) -> None:
        parked = self.remote.post(
            "/execute",
            headers=self.bearer(self.token_a),
            json={
                "graph": {
                    "nodes": [
                        {
                            "node_id": "a1",
                            "action": {
                                "type": "message.send",
                                "parameters": {"message": "secret draft to carol"},
                            },
                        },
                        {"node_id": "end", "node_type": "end", "depends_on": ["a1"]},
                    ]
                },
            },
        ).json()
        self.assertEqual(parked["state"], "waiting_permission")
        body = self.remote.get("/approvals", headers=self.bearer(self.token_b)).text
        # The parked action id, not the node id. A bare "a1" matched a hex character
        # pair inside an unrelated actor's random action id (`act_a1b95f825bf3`), so
        # this assertion failed for reasons that had nothing to do with scoping.
        parked_ids = [
            action["action_id"]
            for entry in json.loads(body)
            for action in entry.get("actions", [])
        ]
        self.assertTrue(parked_ids, "the fixture parks at least one approval")
        for candidate in parked_ids:
            self.assertNotEqual(candidate, parked["nodes"]["a1"]["action_id"],
                                "another actor's approval must not appear")
        self.assertNotIn("secret draft to carol", body)
        # The setup's own run parked one approval for alice; asking again above parked a
        # second. Both are equally invisible to bob, which is the property under test.
        mine = self.remote.get("/approvals", headers=self.bearer(self.token_a)).json()
        self.assertTrue(mine)
        self.assertEqual({entry["actor"] for entry in mine}, {"alice"})

    def test_the_audit_trail_is_scoped_to_its_reader(self) -> None:
        audit = self.remote.get("/audit", headers=self.bearer(self.token_a)).json()
        actors = {record.get("actor") for record in audit["records"]}
        self.assertNotIn("bob", actors)
        self.assertTrue(actors)
        self.assertIn("chain", audit)


class TestWriteScoping(_TwoDevices):
    """The decision side. Reading another actor's work is a leak; deciding on it is a
    takeover -- the human-in-the-loop invariant is only worth as much as the server's
    willingness to check whose human is being asked."""

    # Deciding someone else's parked action is the subject; the action must be parked.
    policy_decision = "ask"

    def parked(self) -> dict[str, str]:
        body = self.remote.post(
            "/execute",
            headers=self.bearer(self.token_a),
            json={
                "graph": {
                    "nodes": [
                        {
                            "node_id": "a1",
                            "action": {
                                "type": "message.send",
                                "parameters": {"message": "alice's own draft"},
                            },
                        },
                        {"node_id": "end", "node_type": "end", "depends_on": ["a1"]},
                    ]
                },
            },
        ).json()
        self.assertEqual(body["state"], "waiting_permission")
        entry = next(
            item
            for item in self.remote.get(
                "/approvals", headers=self.bearer(self.token_a)
            ).json()
            if item["execution_id"] == body["execution_id"]
        )
        return {
            "execution_id": body["execution_id"],
            "action_id": entry["actions"][0]["action_id"],
        }

    def test_a_device_cannot_decide_another_actor_s_action(self) -> None:
        parked = self.parked()
        response = self.remote.post(
            "/approvals",
            headers=self.bearer(self.token_b),
            json={
                "action_id": parked["action_id"],
                "status": "approved",
                "execution_id": parked["execution_id"],
            },
        )
        self.assertEqual(response.status_code, 403, response.text)
        waiting = self.remote.get("/approvals", headers=self.bearer(self.token_a)).json()
        # The refusal must leave this action waiting — not merely leave *some* approval
        # waiting. The setup parks one of its own under this class's `ask` policy, so the
        # assertion is that the action is still there, not that it is the only one.
        self.assertIn(
            parked["execution_id"], [entry["execution_id"] for entry in waiting]
        )

    def test_the_owner_can_still_decide_its_own_action(self) -> None:
        parked = self.parked()
        response = self.remote.post(
            "/approvals",
            headers=self.bearer(self.token_a),
            json={
                "action_id": parked["action_id"],
                "status": "approved",
                "execution_id": parked["execution_id"],
            },
        )
        self.assertEqual(response.status_code, 200, response.text)

    def test_the_machine_operator_can_decide_any_action(self) -> None:
        parked = self.parked()
        response = self.local.post(
            "/approvals",
            json={"action_id": parked["action_id"], "status": "approved"},
        )
        self.assertEqual(response.status_code, 200, response.text)

    def test_a_device_cannot_grant_consent_to_someone_else(self) -> None:
        response = self.remote.post(
            "/consents",
            headers=self.bearer(self.token_b),
            json={"actor_id": "alice", "scope": "system.shell", "max_risk": "critical"},
        )
        self.assertEqual(response.status_code, 403, response.text)
        mine = self.remote.get(
            "/consents?actor_id=alice", headers=self.bearer(self.token_a)
        ).json()
        self.assertNotIn("system.shell", [record["scope"] for record in mine])

    def test_a_device_cannot_read_another_actor_s_consents(self) -> None:
        response = self.remote.get(
            "/consents?actor_id=alice", headers=self.bearer(self.token_b)
        )
        self.assertEqual(response.status_code, 403, response.text)
        own = self.remote.get(
            "/consents?actor_id=bob", headers=self.bearer(self.token_b)
        )
        self.assertEqual(own.status_code, 200, own.text)

    def test_a_device_cannot_revoke_another_device(self) -> None:
        response = self.remote.post(
            "/devices/phone-a/revoke", headers=self.bearer(self.token_b)
        )
        self.assertEqual(response.status_code, 404, response.text)
        self.assertIn(
            "phone-a",
            [device["device_id"] for device in self.local.get("/devices").json()],
        )

    def test_a_device_can_revoke_itself(self) -> None:
        response = self.remote.post(
            "/devices/phone-b/revoke", headers=self.bearer(self.token_b)
        )
        self.assertEqual(response.status_code, 200, response.text)

    def test_a_device_may_ask_for_its_own_consents_without_naming_itself(self) -> None:
        # The server already knows whose credential this is, and the dashboard needs to
        # read its own list on every refresh. Requiring the caller to name itself -- and
        # then refusing the answer when the name is wrong -- is a trap, not a check.
        mine = self.remote.get("/consents", headers=self.bearer(self.token_b))
        self.assertEqual(mine.status_code, 200, mine.text)
        self.assertEqual(
            sorted(record["scope"] for record in mine.json()), ["message.send"]
        )

    def test_the_operator_must_still_name_the_actor_it_means(self) -> None:
        self.assertEqual(self.local.get("/consents").status_code, 400)

    def test_a_device_may_record_its_own_consent_without_naming_itself(self) -> None:
        response = self.remote.post(
            "/consents",
            headers=self.bearer(self.token_b),
            json={"scope": "file.read", "max_risk": "high"},
        )
        self.assertEqual(response.status_code, 200, response.text)
        self.assertEqual(response.json()["granted_by"], "bob")

    def test_a_device_may_withdraw_its_own_consent_without_naming_itself(self) -> None:
        response = self.remote.delete(
            "/consents/message.send", headers=self.bearer(self.token_b)
        )
        self.assertEqual(response.status_code, 200, response.text)
        self.assertEqual(response.json()["revoked"], 1)
        self.assertEqual(self.remote.get("/consents", headers=self.bearer(self.token_b)).json(), [])

    def test_withdrawing_a_consent_does_not_strip_the_other_actors_grant(self) -> None:
        # Both alice and bob hold message.send. Bob withdrawing his decision is not a
        # decision on alice's behalf.
        response = self.remote.delete(
            "/consents/message.send", headers=self.bearer(self.token_b)
        )
        self.assertEqual(response.status_code, 200, response.text)
        alice = self.local.get("/consents", params={"actor_id": "alice"}).json()
        self.assertIn("message.send", [record["scope"] for record in alice])

    def test_a_device_cannot_withdraw_another_actors_consent(self) -> None:
        response = self.remote.delete(
            "/consents/message.send?actor_id=alice", headers=self.bearer(self.token_b)
        )
        self.assertEqual(response.status_code, 403, response.text)
        alice = self.local.get("/consents", params={"actor_id": "alice"}).json()
        self.assertIn("message.send", [record["scope"] for record in alice])

    def test_the_operator_must_name_the_actor_whose_consent_it_withdraws(self) -> None:
        response = self.local.delete("/consents/message.send")
        self.assertEqual(response.status_code, 400, response.text)

    def test_withdrawing_a_consent_that_actor_does_not_hold_is_not_found(self) -> None:
        # A 200 here would tell the caller their decision was recorded when nothing
        # changed. The scope exists (alice holds it) but bob does not.
        response = self.remote.delete(
            "/consents/file.read", headers=self.bearer(self.token_b)
        )
        self.assertEqual(response.status_code, 404, response.text)
        self.assertIn(
            "message.send",
            [record["scope"] for record in self.remote.get(
                "/consents", headers=self.bearer(self.token_b)
            ).json()],
        )


if __name__ == "__main__":
    unittest.main()
