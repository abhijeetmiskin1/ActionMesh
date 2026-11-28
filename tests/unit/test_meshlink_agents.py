"""MeshLink — the agent side of the mesh.

A paired device becomes a *participant*, not just a controller. These tests pin
down the properties that make that safe, and they deliberately go through the real
HTTP surface with a real pairing-issued credential rather than calling the registry
directly:

* admission requires a pairing credential -- the device proves a principal it was
  given, it does not mint one;
* a device can only ever act as itself, whatever a request body claims;
* a claim is exactly-once, so two agents cannot both perform the same side effect;
* an agent's own "it worked" is never recorded as independent verification;
* one device cannot complete another device's run.
"""

from __future__ import annotations

import unittest

from fastapi.testclient import TestClient

from actionmesh.api import create_app
from actionmesh.core.devices import DeviceRegistry
from actionmesh.core.identity import IdentityStore
from actionmesh.protocol.models import DeviceKind

LOCAL = ("127.0.0.1", 45123)  # pairing codes are minted at the laptop

def _app() -> object:
    identities = IdentityStore()
    return create_app(
        identities=identities,
        devices=DeviceRegistry(identities=identities),
    )

def _paired_device(app: object, *, device_id: str = "phone-1") -> str:
    """Pair a phone exactly as the product does, and return its bearer token."""
    client = TestClient(app, client=LOCAL)  # type: ignore[arg-type]
    laptop = "laptop-1"
    registry: DeviceRegistry = app.state.devices  # type: ignore[attr-defined]
    registry.enroll(
        device_id=laptop,
        kind=DeviceKind.LAPTOP,
        name="Laptop",
        platform="macos",
        capabilities=["message.send"],
    )
    code = client.post("/pairing/code", json={"device_id": laptop}).json()["code"]
    response = client.post(
        "/pair", json={"code": code, "device_id": device_id, "actor_id": "actor-1"}
    )
    assert response.status_code == 200, response.text
    return str(response.json()["token"])

class TestAgentRegistration(unittest.TestCase):
    def setUp(self) -> None:
        self.app = _app()
        self.client = TestClient(self.app, client=LOCAL)  # type: ignore[arg-type]

    def test_a_device_without_a_credential_cannot_register(self) -> None:
        # The whole point of /agents/*: admission is by proven credential, so the
        # refusal comes before anything about the device is considered.
        response = self.client.post(
            "/agents/register", json={"kind": "laptop", "capabilities": []}
        )
        self.assertEqual(response.status_code, 401)

    def test_a_credential_that_was_never_paired_cannot_register(self) -> None:
        response = self.client.post(
            "/agents/register",
            json={"kind": "laptop", "capabilities": []},
            headers={"authorization": "Bearer not-a-real-token"},
        )
        self.assertEqual(response.status_code, 401)

    def test_a_paired_device_registers_as_itself(self) -> None:
        token = _paired_device(self.app)
        response = self.client.post(
            "/agents/register",
            json={
                "kind": "laptop",
                # A body claiming a different identity is simply not consulted.
                "device_id": "somebody-else",
                "name": "Paired Laptop",
                "platform": "macos",
                "arch": "arm64",
                "agent_version": "0.2.0",
                "capabilities": ["message.send"],
            },
            headers={"authorization": f"Bearer {token}"},
        )
        self.assertEqual(response.status_code, 200, response.text)
        body = response.json()
        self.assertEqual(body["device_id"], "phone-1")
        self.assertEqual(body["capabilities"], ["message.send"])
        registry: DeviceRegistry = self.app.state.devices  # type: ignore[attr-defined]
        self.assertIsNotNone(registry.devices.get("phone-1"))
        self.assertIsNone(registry.devices.get("somebody-else"))

    def test_a_capability_this_deployment_does_not_implement_is_refused(self) -> None:
        # Advertising work that can never be served would let a controller plan
        # against a promise nobody can keep.
        token = _paired_device(self.app)
        response = self.client.post(
            "/agents/register",
            json={"kind": "laptop", "capabilities": ["device.files.teleport"]},
            headers={"authorization": f"Bearer {token}"},
        )
        self.assertEqual(response.status_code, 422)
        self.assertIn("unknown capability", response.json()["detail"])

class TestHeartbeat(unittest.TestCase):
    def setUp(self) -> None:
        self.app = _app()
        self.client = TestClient(self.app, client=LOCAL)  # type: ignore[arg-type]
        self.token = _paired_device(self.app)

    def test_a_device_without_a_credential_cannot_heartbeat(self) -> None:
        self.assertEqual(self.client.post("/agents/heartbeat").status_code, 401)

    def test_heartbeat_makes_the_device_online(self) -> None:
        registry: DeviceRegistry = self.app.state.devices  # type: ignore[attr-defined]
        registry.register(registry.devices["phone-1"])
        response = self.client.post(
            "/agents/heartbeat", headers={"authorization": f"Bearer {self.token}"}
        )
        self.assertEqual(response.status_code, 200)
        self.assertTrue(response.json()["online"])

    def test_heartbeat_for_an_unregistered_device_is_a_404(self) -> None:
        registry: DeviceRegistry = self.app.state.devices  # type: ignore[attr-defined]
        registry.devices.pop("phone-1", None)
        response = self.client.post(
            "/agents/heartbeat", headers={"authorization": f"Bearer {self.token}"}
        )
        self.assertEqual(response.status_code, 404)

class TestClaimAndComplete(unittest.TestCase):
    """The remote execution loop: claim work once, report it once."""

    def setUp(self) -> None:
        self.app = _app()
        self.client = TestClient(self.app, client=LOCAL)  # type: ignore[arg-type]
        app_any = self.app
        self.device_id = "laptop-2"
        self.token = _paired_device(app_any, device_id=self.device_id)
        self.engine = app_any.state.engine  # type: ignore[attr-defined]
        self.registry: DeviceRegistry = app_any.state.devices  # type: ignore[attr-defined]
        # Pairing already enrolled this device and bound its identity; the agent
        # registering itself later must reuse that identity rather than mint a
        # second one, so the test does not enroll it again here.
        self.headers = {"authorization": f"Bearer {self.token}"}

    def _queue(self, execution_id: str = "exec_remote_1") -> None:
        from actionmesh.core.executor.engine import RemoteHandoff

        self.engine._remote_nodes[f"{execution_id}:a1"] = RemoteHandoff(
            execution_id=execution_id,
            node_id="a1",
            action_id="act_1",
            action_type="message.send",
            device_id=self.device_id,
            parameters={"message": "hi"},
        )

    def test_an_empty_queue_reports_no_work_rather_than_an_error(self) -> None:
        response = self.client.post("/agents/claim", json={}, headers=self.headers)
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.json(), {"claimed": False})

    def test_a_claim_hands_the_work_to_the_addressed_device(self) -> None:
        self._queue()
        response = self.client.post("/agents/claim", json={}, headers=self.headers)
        self.assertEqual(response.status_code, 200)
        body = response.json()
        self.assertTrue(body["claimed"])
        self.assertEqual(body["execution_id"], "exec_remote_1")
        self.assertEqual(body["action_type"], "message.send")
        self.assertEqual(body["parameters"], {"message": "hi"})
        # The authorized definition travels with the work.
        self.assertEqual(body["definition"]["name"], "message.send")

    def test_a_claim_is_exactly_once(self) -> None:
        # The duplicate-execution guard. Two agents racing for the same side effect
        # must not both be told to run it.
        self._queue()
        first = self.client.post("/agents/claim", json={}, headers=self.headers).json()
        second = self.client.post("/agents/claim", json={}, headers=self.headers).json()
        self.assertTrue(first["claimed"])
        self.assertFalse(second["claimed"])

    def test_work_for_another_device_cannot_be_claimed(self) -> None:
        from actionmesh.core.executor.engine import RemoteHandoff

        self.engine._remote_nodes["exec_remote_1:a1"] = RemoteHandoff(
            execution_id="exec_remote_1",
            node_id="a1",
            action_id="act_1",
            action_type="message.send",
            device_id="someone-else",
            parameters={},
        )
        response = self.client.post("/agents/claim", json={}, headers=self.headers)
        self.assertEqual(response.json(), {"claimed": False})

    def test_completion_is_recorded_as_unverified_evidence(self) -> None:
        # An executor reporting success is not independent verification, and the
        # record must never imply that it is.
        self._queue()
        self.client.post("/agents/claim", json={}, headers=self.headers)
        response = self.client.post(
            "/agents/complete",
            json={"execution_id": "exec_remote_1", "success": True, "result": {"sent": True}},
            headers=self.headers,
        )
        self.assertEqual(response.status_code, 200, response.text)
        body = response.json()
        self.assertFalse(body["independently_verified"])
        self.assertEqual(body["state"], "success")

    def test_a_device_cannot_complete_work_it_never_claimed(self) -> None:
        self._queue()
        response = self.client.post(
            "/agents/complete",
            json={"execution_id": "exec_remote_1", "success": True},
            headers=self.headers,
        )
        self.assertEqual(response.status_code, 404)

    def test_completion_requires_a_credential(self) -> None:
        response = self.client.post(
            "/agents/complete", json={"execution_id": "exec_remote_1", "success": True}
        )
        self.assertEqual(response.status_code, 401)

    def test_a_run_cancelled_after_it_was_claimed_cannot_be_recorded_as_done(self) -> None:
        # The agent may already have performed the side effect. Recording "success"
        # would assert an outcome nobody independently observed, and recording
        # "cancelled" would claim the effect never happened. Both are guesses, so the
        # completion is refused and the run keeps its own state.
        self._queue()
        self.client.post("/agents/claim", json={}, headers=self.headers)
        self.engine.cancel("exec_remote_1")
        response = self.client.post(
            "/agents/complete",
            json={"execution_id": "exec_remote_1", "success": True},
            headers=self.headers,
        )
        self.assertEqual(response.status_code, 409)
        self.assertIn("cancelled after it was claimed", response.json()["detail"])

if __name__ == "__main__":
    unittest.main()
