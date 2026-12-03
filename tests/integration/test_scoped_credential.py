"""Scoped integration credentials vs the owner control-plane key (Campaign A01).

The previous Vantage acceptance disabled `ACTIONMESH_API_KEY` to let Vantage's Bearer-only
client through — legitimate isolated testing, but it did not prove the *normal packaged*
configuration works. The fix: a valid Bearer credential satisfies authentication for the
integration surface (`/vantage/v1/*`) only; every operator route still needs the shared
API key, so a scoped credential can never reach it.

This boots a real app with the API key ENABLED and a real pairing credential, then asserts
the distinction both ways.
"""

from __future__ import annotations

import contextlib
import json
import os
import tempfile
import unittest

from fastapi.testclient import TestClient

from actionmesh.api import create_app

LOCAL = ("127.0.0.1", 45123)
KEY = "owner-control-plane-key"


class TestScopedCredentialVsOwnerKey(unittest.TestCase):
    def setUp(self) -> None:
        for name in ("ACTIONMESH_API_KEY", "ACTIONMESH_POLICY_FILE", "ACTIONMESH_AGENT",
                     "ACTIONMESH_ALLOW_SHELL"):
            self.addCleanup(os.environ.pop, name, None)
            os.environ.pop(name, None)
        os.environ["ACTIONMESH_API_KEY"] = KEY
        # The laptop agent enrolls this machine, which pairing requires.
        os.environ["ACTIONMESH_AGENT"] = "1"
        self.app = create_app()
        self.stack = contextlib.ExitStack()
        self.addCleanup(self.stack.close)
        self.client = self.stack.enter_context(TestClient(self.app, client=LOCAL))
        if getattr(self.app.state, "credentials", None) is None:
            self.skipTest("credential store did not open")

    def _issue(self) -> str:
        # A real paired credential through the product's own pairing flow.
        h = {"x-api-key": KEY}
        self.client.post("/consents", headers=h, json={
            "actor_id": "vantage-agent", "scope": "device.file.list",
            "max_risk": "high", "reason": "a01 acceptance"})
        code = self.client.post("/pairing/code", headers=h, json={
            "device_id": "laptop-1", "max_risk": "high"}).json()["code"]
        paired = self.client.post("/pair", headers=h, json={
            "code": code, "device_id": "vantage-dev",
            "actor_id": "vantage-agent", "name": "Vantage"}).json()
        return paired["token"]

    def test_operator_route_needs_the_key_even_with_the_key_enabled(self) -> None:
        # No key, no bearer: /approvals is refused.
        self.assertEqual(self.client.get("/approvals").status_code, 401)

    def test_a_bearer_alone_cannot_reach_an_operator_route(self) -> None:
        token = self._issue()
        r = self.client.get("/approvals", headers={"Authorization": f"Bearer {token}"})
        self.assertIn(r.status_code, (401, 403),
                      "a scoped integration credential must not open /approvals")

    def test_a_bearer_authenticates_the_integration_surface(self) -> None:
        token = self._issue()
        r = self.client.get("/vantage/v1/discover",
                            headers={"Authorization": f"Bearer {token}"})
        self.assertEqual(r.status_code, 200, r.text)
        self.assertTrue(r.json()["ok"])
        self.assertEqual(r.json()["service"], "actionmesh")

    def test_the_key_opens_the_operator_route(self) -> None:
        r = self.client.get("/approvals", headers={"x-api-key": KEY})
        self.assertEqual(r.status_code, 200, r.text)
