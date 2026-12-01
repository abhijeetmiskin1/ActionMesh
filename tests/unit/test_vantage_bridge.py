"""G12 Vantage bridge: a versioned, authenticated descriptor surface.

These tests exercise the *bridge* specifically, not the pipeline it rides on:

* the contract descriptor reports a version and the registry's real capabilities;
* an unknown contract version is refused with 409, not silently served;
* a revoked credential is refused (the bearer middleware is the boundary);
* the bridge adds no authority — a body still carrying ``grants``/``policy`` is
  refused by the ordinary ``/execute`` path, so a Vantage client cannot self-grant;
* the incident/evidence projections are scoped to the caller and read from the
  mission store, never a hollow receipt.

The contract/incident/evidence routes read existing state only; the propose →
execute → approve flow is the existing pipeline and is covered by ``test_api``.
"""

from __future__ import annotations

import time
import unittest
from datetime import UTC, datetime, timedelta

from fastapi.testclient import TestClient

from actionmesh.api import create_app
from actionmesh.core.credentials import CredentialStore
from actionmesh.core.identity import IdentityStore
from actionmesh.protocol.models import DeviceKind
from actionmesh.voiceos import vantage_bridge
from tests.support import (
    install_policy_for_class,
    restore_policy_for_class,
)

LOCAL = ("127.0.0.1", 45123)  # the machine's own operator view


class TestVantageBridgeContract(unittest.TestCase):
    """The descriptor surface: versions, capabilities, and the operations map."""

    @classmethod
    def setUpClass(cls) -> None:
        install_policy_for_class(cls, "message.send")
        cls.client = TestClient(create_app(), client=LOCAL)

    @classmethod
    def tearDownClass(cls) -> None:
        restore_policy_for_class(cls)

    def test_contract_descriptor_has_version_and_capabilities(self) -> None:
        response = self.client.get("/bridge/v1/contract")
        self.assertEqual(response.status_code, 200)
        body = response.json()
        self.assertEqual(body["contract_version"], vantage_bridge.BRIDGE_CONTRACT_VERSION)
        self.assertEqual(body["protocol_version"], "AMP/1.0")
        self.assertEqual(body["api_contract"], vantage_bridge.API_CONTRACT)
        # The registry discovers the seeded mock capabilities; the descriptor must
        # report them rather than an empty or invented list.
        self.assertGreater(len(body["capabilities"]), 0)
        actions = {cap["action"] for cap in body["capabilities"]}
        self.assertIn("message.send", actions)
        # Every operation names a real route a Vantage client would call.
        paths = {op["path"] for op in body["operations"]}
        self.assertIn("/plan", paths)
        self.assertIn("/execute", paths)
        self.assertIn("/approvals", paths)
        self.assertIn("/executions/{execution_id}/cancel", paths)
        self.assertFalse(body["authority"]["grants_in_request_body"])
        self.assertFalse(body["authority"]["policy_in_request_body"])

    def test_current_contract_version_is_accepted(self) -> None:
        response = self.client.get(
            "/bridge/v1/contract",
            params={"contract_version": str(vantage_bridge.BRIDGE_CONTRACT_VERSION)},
        )
        self.assertEqual(response.status_code, 200)

    def test_unknown_contract_version_is_refused_with_409(self) -> None:
        response = self.client.get("/bridge/v1/contract", params={"contract_version": "999"})
        self.assertEqual(response.status_code, 409)

    def test_non_integer_contract_version_is_refused_with_409(self) -> None:
        response = self.client.get("/bridge/v1/contract", params={"contract_version": "v2"})
        self.assertEqual(response.status_code, 409)

    def test_contract_descriptor_carries_no_authority(self) -> None:
        body = self.client.get("/bridge/v1/contract").json()
        # A descriptor is data, not a grant: it names no scopes and authorizes nothing.
        self.assertNotIn("grants", body)
        self.assertNotIn("policy", body)


class _Pairing(unittest.TestCase):
    """Shared setup: an enrolled identity and a pair-issued credential."""

    actor_id = "actor-bridge"

    @classmethod
    def _mint(cls, client: TestClient, *, actor_id: str | None = None) -> tuple[str, str]:
        """Enroll a device and mint a credential. Returns ``(credential_id, token)``."""
        identities: IdentityStore = client.app.state.identities
        credentials: CredentialStore = client.app.state.credentials
        identity = identities.enroll("bridge-phone", DeviceKind.PHONE)
        record, token = credentials.issue(
            identity_id=identity.identity_id,
            actor_id=actor_id or cls.actor_id,
            max_risk=_low_risk(),
        )
        return record.credential_id, token


def _low_risk():  # type: ignore[no-untyped-def]
    from actionmesh.protocol.models import RiskLevel

    return RiskLevel.LOW


class TestVantageBridgeAuthentication(_Pairing):
    """Authentication is the bearer middleware's, and it fails closed."""

    @classmethod
    def setUpClass(cls) -> None:
        install_policy_for_class(cls, "message.send")
        cls.client = TestClient(create_app(), client=LOCAL)
        # The credential is bound to a non-loopback-hosted test client too, so the
        # https rule is not what *this* class is asserting; see the revoked case.
        cls.credential_id, cls.token = cls._mint(cls.client)

    @classmethod
    def tearDownClass(cls) -> None:
        restore_policy_for_class(cls)

    def test_a_live_credential_reaches_the_contract(self) -> None:
        response = self.client.get(
            "/bridge/v1/contract",
            headers={"authorization": f"Bearer {self.token}"},
        )
        self.assertEqual(response.status_code, 200)

    def test_a_revoked_credential_is_refused(self) -> None:
        # Revoke through the store (the same act a lost-phone revocation performs),
        # then present the still-in-memory token: the middleware must answer 401.
        self.client.app.state.credentials.revoke(self.credential_id)
        response = self.client.get(
            "/bridge/v1/contract",
            headers={"authorization": f"Bearer {self.token}"},
        )
        self.assertEqual(response.status_code, 401)

    def test_an_expired_credential_is_refused(self) -> None:
        identities: IdentityStore = self.client.app.state.identities
        credentials: CredentialStore = self.client.app.state.credentials
        identity = identities.enroll("expired-phone", DeviceKind.PHONE)
        past = datetime.now(UTC) - timedelta(seconds=5)
        record, token = credentials.issue(
            identity_id=identity.identity_id,
            actor_id="actor-expired",
            max_risk=_low_risk(),
            now=past - timedelta(days=1),
            ttl_s=1.0,
        )
        self.assertTrue(record.is_expired())
        response = self.client.get(
            "/bridge/v1/contract",
            headers={"authorization": f"Bearer {token}"},
        )
        self.assertEqual(response.status_code, 401)


class TestVantageBridgeAddsNoAuthority(unittest.TestCase):
    """A bridge client is an ordinary client: it cannot manufacture authorization."""

    @classmethod
    def setUpClass(cls) -> None:
        install_policy_for_class(cls, "message.send")
        cls.client = TestClient(create_app(), client=LOCAL)

    @classmethod
    def tearDownClass(cls) -> None:
        restore_policy_for_class(cls)

    def test_a_body_carrying_grants_is_refused_through_the_real_pipeline(self) -> None:
        # The bridge names /execute as the execution route; there is no bridge-specific
        # execute that would launder a self-supplied grant. The existing route refuses it.
        response = self.client.post(
            "/execute",
            json={
                "graph": {"nodes": [{"node_id": "end", "node_type": "end"}]},
                "grants": [{"scope": "message.send"}],
            },
        )
        self.assertEqual(response.status_code, 400)

    def test_a_body_carrying_policy_is_refused_through_the_real_pipeline(self) -> None:
        response = self.client.post(
            "/execute",
            json={
                "graph": {"nodes": [{"node_id": "end", "node_type": "end"}]},
                "policy": {"rules": [{"action": "message.send", "decision": "allow"}]},
            },
        )
        self.assertEqual(response.status_code, 400)


class TestVantageBridgeVersionCheck(unittest.TestCase):
    """The pure version check, tested directly so its contract is explicit."""

    def test_none_means_current(self) -> None:
        self.assertEqual(
            vantage_bridge.check_contract_version(None),
            vantage_bridge.BRIDGE_CONTRACT_VERSION,
        )

    def test_matching_version_returns_it(self) -> None:
        self.assertEqual(
            vantage_bridge.check_contract_version(str(vantage_bridge.BRIDGE_CONTRACT_VERSION)),
            vantage_bridge.BRIDGE_CONTRACT_VERSION,
        )

    def test_mismatch_raises(self) -> None:
        with self.assertRaises(vantage_bridge.UnsupportedContractVersion):
            vantage_bridge.check_contract_version("999")

    def test_bool_is_not_a_version(self) -> None:
        with self.assertRaises(vantage_bridge.UnsupportedContractVersion):
            vantage_bridge.check_contract_version(True)


class TestVantageBridgeIncidentAndEvidence(unittest.TestCase):
    """The read projections over the mission store, scoped to the caller's actor."""

    @classmethod
    def setUpClass(cls) -> None:
        install_policy_for_class(cls, "message.send")
        cls.client = TestClient(create_app(), client=LOCAL)

    @classmethod
    def tearDownClass(cls) -> None:
        restore_policy_for_class(cls)

    def _store_mission_with_incident(self) -> tuple[str, str]:
        from actionmesh.voiceos.continuum_mission import Mission

        store = self.client.app.state.mission_store
        mission = Mission(
            mission_id="m-bridge",
            objective="keep the demo service up",
            actor_id="actor-bridge",
            resources=("demo.service",),
        )
        store.save_mission(mission)
        incident = {
            "incident_id": "inc_bridge_1",
            "resource": "demo.service",
            "symptom": "the process is not running",
            "conclusion": "process_absent",
            "state": "open",
            "at": time.time(),
            "hypotheses": [
                {
                    "hypothesis_id": "inc_bridge_1-process_absent",
                    "fault": "process_absent",
                    "resource": "demo.service",
                    "description": "the managed process is not running",
                    "confidence": "direct",
                    "status": "supported",
                    "missing": [],
                    "repair_target": "demo.service",
                }
            ],
            # A hostile payload: observation detail that must not cross the boundary.
            "observations": [{"detail": "SUPER-SECRET-STDOUT"}],
            "evidence": ["ev-1"],
        }
        from types import SimpleNamespace

        row = SimpleNamespace(**incident)
        row.as_dict = lambda: incident  # type: ignore[method-assign]
        store.save_incident(row, mission_id="m-bridge", state="open")
        return "m-bridge", "inc_bridge_1"

    def test_incident_projection_hides_raw_observation_detail(self) -> None:
        mission_id, incident_id = self._store_mission_with_incident()
        response = self.client.get(f"/bridge/v1/incidents/{incident_id}")
        self.assertEqual(response.status_code, 200)
        body = response.json()
        self.assertEqual(body["mission_id"], mission_id)
        self.assertEqual(body["incident"]["incident_id"], incident_id)
        self.assertEqual(body["incident"]["conclusion"], "process_absent")
        # The structured hypothesis survives; the free-text observation does not.
        self.assertEqual(len(body["incident"]["hypotheses"]), 1)
        self.assertNotIn("observations", body["incident"])
        self.assertNotIn("SUPER-SECRET-STDOUT", response.text)

    def test_unknown_incident_is_not_found(self) -> None:
        response = self.client.get("/bridge/v1/incidents/inc_missing")
        self.assertEqual(response.status_code, 404)

    def test_evidence_bundle_carries_incidents_and_withholds_verification(self) -> None:
        mission_id, _incident_id = self._store_mission_with_incident()
        response = self.client.get(f"/bridge/v1/missions/{mission_id}/evidence")
        self.assertEqual(response.status_code, 200)
        body = response.json()
        self.assertEqual(body["mission_id"], mission_id)
        self.assertGreaterEqual(len(body["incidents"]), 1)
        self.assertIn("receipts", body)
        self.assertIn("unavailable", body)
        self.assertFalse(body["verification"]["executor_certifies_itself"])
        self.assertNotIn("SUPER-SECRET-STDOUT", response.text)

    def test_unknown_mission_evidence_is_not_found(self) -> None:
        response = self.client.get("/bridge/v1/missions/m-missing/evidence")
        self.assertEqual(response.status_code, 404)


class TestVantageBridgeScopesToActor(_Pairing):
    """A paired credential only reads its own mission's evidence, over loopback."""

    @classmethod
    def setUpClass(cls) -> None:
        install_policy_for_class(cls, "message.send")
        cls.client = TestClient(create_app(), client=LOCAL)
        cls.credential_id, cls.token = cls._mint(cls.client, actor_id="actor-a")
        from actionmesh.voiceos.continuum_mission import Mission

        store = cls.client.app.state.mission_store
        # One mission owned by the credential's actor, one owned by someone else.
        store.save_mission(
            Mission(
                mission_id="m-mine", objective="mine", actor_id="actor-a",
                resources=("a.service",),
            )
        )
        store.save_mission(
            Mission(
                mission_id="m-theirs", objective="theirs", actor_id="actor-b",
                resources=("b.service",),
            )
        )

    @classmethod
    def tearDownClass(cls) -> None:
        restore_policy_for_class(cls)

    def test_own_mission_is_readable(self) -> None:
        response = self.client.get(
            "/bridge/v1/missions/m-mine/evidence",
            headers={"authorization": f"Bearer {self.token}"},
        )
        self.assertEqual(response.status_code, 200)

    def test_another_actors_mission_is_indistinguishable_from_missing(self) -> None:
        response = self.client.get(
            "/bridge/v1/missions/m-theirs/evidence",
            headers={"authorization": f"Bearer {self.token}"},
        )
        self.assertEqual(response.status_code, 404)


class TestVantageBridgeTransportBoundary(unittest.TestCase):
    """A bearer token over plaintext remote is refused; the bridge is not a widening."""

    @classmethod
    def setUpClass(cls) -> None:
        install_policy_for_class(cls, "message.send")
        # A non-loopback peer: the credential authenticates, but the transport is http.
        cls.client = TestClient(create_app(), client=("203.0.113.10", 50000))
        identities: IdentityStore = cls.client.app.state.identities
        credentials: CredentialStore = cls.client.app.state.credentials
        identity = identities.enroll("remote-phone", DeviceKind.PHONE)
        _record, cls.token = credentials.issue(
            identity_id=identity.identity_id, actor_id="actor-remote", max_risk=_low_risk()
        )

    @classmethod
    def tearDownClass(cls) -> None:
        restore_policy_for_class(cls)

    def test_a_remote_credential_over_http_is_refused(self) -> None:
        response = self.client.get(
            "/bridge/v1/contract",
            headers={"authorization": f"Bearer {self.token}"},
        )
        self.assertEqual(response.status_code, 403)

    def test_a_remote_caller_with_no_credential_is_refused(self) -> None:
        response = self.client.get("/bridge/v1/contract")
        self.assertEqual(response.status_code, 401)


if __name__ == "__main__":
    unittest.main()
