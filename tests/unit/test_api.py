"""C8 REST API tests."""

from __future__ import annotations

import unittest

from fastapi.testclient import TestClient

from actionmesh.api import create_app

LOCAL = ("127.0.0.1", 45123)  # the machine's own operator view


class TestApi(unittest.TestCase):
    @classmethod
    def setUpClass(cls) -> None:
        from tests.support import install_policy_for_class
        # A body may no longer carry the policy it is judged by; the deployment's
        # standing policy is what authorizes an action, alongside the actor's consent.
        install_policy_for_class(
            cls, "message.send", "file.share", "payment.prepare", "payment.confirm",
        )
        cls.client = TestClient(create_app(), client=LOCAL)

    @classmethod
    def tearDownClass(cls) -> None:
        from tests.support import restore_policy_for_class
        restore_policy_for_class(cls)

    def test_health(self) -> None:
        response = self.client.get("/health")
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.json()["protocol"], "AMP/1.0")

    def test_ready_reports_the_configured_policy_shape(self) -> None:
        # /ready explains the standing policy so the shell can show deny-by-default
        # and what is allowed -- without exposing any way to change it.
        response = self.client.get("/ready")
        self.assertEqual(response.status_code, 200)
        policy = response.json()["policy"]
        self.assertTrue(policy["configured"], policy)
        self.assertEqual(policy["default_decision"], "deny")
        self.assertGreaterEqual(policy["rule_count"], 1)
        self.assertTrue(all("action" in r and "decision" in r for r in policy["rules"]))

    def test_capabilities_are_discoverable(self) -> None:
        response = self.client.get("/capabilities", params={"provider": "mock"})
        self.assertEqual(response.status_code, 200)
        self.assertEqual(len(response.json()), 16)

    def test_execute_requires_authorization_context(self) -> None:
        response = self.client.post(
            "/execute",
            json={"graph": {"nodes": [
                {"node_id": "a1", "action": {
                    "type": "message.send", "parameters": {"message": "hello"}
                }},
                {"node_id": "end", "node_type": "end", "depends_on": ["a1"]},
            ]}},
        )
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.json()["state"], "denied")

    def test_execute_runs_authorized_graph_and_can_be_looked_up(self) -> None:
        consent = self.client.post(
            "/consents",
            json={"actor_id": "user-1", "scope": "message.send", "max_risk": "high"},
        )
        self.assertEqual(consent.status_code, 200)
        response = self.client.post(
            "/execute",
            json={
                "graph": {
                    "intent": "send hello",
                    "nodes": [
                        {"node_id": "a1", "action": {
                            "type": "message.send",
                            "parameters": {"message": "hello", "to": "mom"},
                        }},
                        {"node_id": "end", "node_type": "end", "depends_on": ["a1"]},
                    ],
                },
                "actor": {"id": "user-1"},
            },
        )
        self.assertEqual(response.status_code, 200)
        body = response.json()
        self.assertEqual(body["state"], "success")
        lookup = self.client.get(f"/executions/{body['execution_id']}")
        self.assertEqual(lookup.status_code, 200)
        self.assertEqual(lookup.json()["state"], "success")
        event_types = [
            event.event_type
            for event in self.client.app.state.engine.events.history(body["execution_id"])
        ]
        self.assertEqual(
            event_types,
            [
                "execution.started",
                # The decision that let the work run is published too, so "policy
                # decides" is observable rather than merely asserted.
                "authorization.decided",
                # C19: the node is announced as it begins, so a phone watching a
                # long-running laptop action sees "running", not just the result.
                "node.started",
                "node.completed",
                "execution.progress",
                # The END marker is bookkeeping: it completes, but has no action, so
                # it produces no authorization/node.started of its own.
                "node.completed",
                "execution.progress",
                "execution.completed",
            ],
        )

    def test_request_body_cannot_inject_permission_grants(self) -> None:
        response = self.client.post(
            "/execute",
            json={
                "graph": {"nodes": [{"node_id": "end", "node_type": "end"}]},
                "grants": [{"scope": "message.send"}],
            },
        )
        self.assertEqual(response.status_code, 400)

    def test_consent_is_scoped_to_the_granting_actor(self) -> None:
        self.client.post(
            "/consents",
            json={"actor_id": "owner", "scope": "message.send", "max_risk": "high"},
        )
        response = self.client.post(
            "/execute",
            json={
                "actor": {"id": "different-user"},
                "graph": {"nodes": [
                    {"node_id": "message", "action": {
                        "type": "message.send", "parameters": {"message": "hello"}
                    }},
                    {"node_id": "end", "node_type": "end", "depends_on": ["message"]},
                ]},
            },
        )
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.json()["state"], "denied")

    def test_request_cannot_opt_into_high_risk_execution(self) -> None:
        consent = self.client.post(
            "/consents",
            json={"actor_id": "high-risk-user", "scope": "file.share", "max_risk": "high"},
        )
        self.assertEqual(consent.status_code, 200)
        response = self.client.post(
            "/execute",
            json={
                "actor": {"id": "high-risk-user"},
                "allow_high_risk": True,
                "graph": {"nodes": [
                    {"node_id": "file", "action": {
                        "type": "file.share",
                        "parameters": {"path": "/a", "target": "bob"},
                    }},
                    {"node_id": "end", "node_type": "end", "depends_on": ["file"]},
                ]},
            },
        )
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.json()["state"], "waiting_permission")

    def test_malformed_graph_is_rejected(self) -> None:
        response = self.client.post("/execute", json={"graph": {"nodes": "nope"}})
        self.assertEqual(response.status_code, 400)

    def test_unknown_execution_is_not_found(self) -> None:
        response = self.client.get("/executions/missing")
        self.assertEqual(response.status_code, 404)

    def test_execution_and_consent_lists_are_scoped(self) -> None:
        executions = self.client.get("/executions")
        self.assertEqual(executions.status_code, 200)
        consents = self.client.get("/consents", params={"actor_id": "user-1"})
        self.assertEqual(consents.status_code, 200)
        self.assertTrue(all(item["granted_by"] == "user-1" for item in consents.json()))

    def test_approval_prompt_reports_the_registry_risk_not_the_callers(self) -> None:
        # `Action.risk_level` defaults to MEDIUM when a request omits it. If the pending
        # list echoes that field, a human is told a CRITICAL payment is "medium" on the
        # screen where they decide to approve it. The registry is authoritative.
        self.client.post(
            "/consents",
            json={"actor_id": "user-9", "scope": "payment.prepare", "max_risk": "critical"},
        )
        parked = self.client.post(
            "/execute",
            json={
                "actor": {"id": "user-9"},
                "graph": {
                    "nodes": [
                        {"node_id": "a1", "action": {
                            "type": "payment.prepare",
                            "parameters": {"recipient": "alex", "amount": 5},
                        }},
                        {"node_id": "end", "node_type": "end", "depends_on": ["a1"]},
                    ]
                },
            },
        )
        self.assertEqual(parked.json()["state"], "waiting_permission")
        waiting = self.client.get("/approvals").json()
        entry = next(item for item in waiting if item["execution_id"] == parked.json()["execution_id"])
        action = entry["actions"][0]
        self.assertEqual(action["risk_level"], "critical")

    def test_approval_and_cancel_endpoints(self) -> None:
        approval = self.client.post(
            "/approvals", json={"action_id": "act-1", "status": "approved"}
        )
        self.assertEqual(approval.status_code, 200)
        self.assertEqual(approval.json()["status"], "approved")
        cancel = self.client.post("/executions/missing/cancel")
        self.assertEqual(cancel.status_code, 404)


class TestPlanEndpoint(unittest.TestCase):
    """``POST /plan`` proposes; it never authorizes, approves or executes."""

    @classmethod
    def setUpClass(cls) -> None:
        cls.client = TestClient(create_app(), client=LOCAL)

    def test_plan_proposes_actions_without_running_them(self) -> None:
        before = len(self.client.get("/executions").json())
        response = self.client.post("/plan", json={"intent": "tell mom I'll be late"})
        self.assertEqual(response.status_code, 200)
        body = response.json()
        self.assertEqual([item["type"] for item in body["actions"]], ["message.send"])
        self.assertEqual(set(body["actions"][0]), {"type", "parameters"})
        # Proposing is not doing.
        self.assertEqual(len(self.client.get("/executions").json()), before)

    def test_plan_explains_an_unmatched_intent_instead_of_guessing(self) -> None:
        body = self.client.post("/plan", json={"intent": "write me a sonnet"}).json()
        self.assertEqual(body["actions"], [])
        self.assertTrue(any("no rule matched" in note for note in body["notes"]))

    def test_plan_requires_a_non_empty_string_intent(self) -> None:
        for payload in ({"intent": "   "}, {"intent": 7}, {}):
            with self.subTest(payload=payload):
                self.assertEqual(self.client.post("/plan", json=payload).status_code, 400)

    def test_plan_uses_the_model_backed_planner_when_one_is_configured(self) -> None:
        # With a model provider configured, /plan must answer through the same
        # model-backed planner as the VoiceOS turn (app.state.voiceos_planner), not
        # silently fall back to the deterministic rules. An injected planner that
        # answers distinctly proves the route consults it; the real wrapper's fallback
        # behaviour is covered by the LLM planner's own tests.
        from actionmesh.core.planner import Plan, ProposedAction

        class _MarkingPlanner:
            async def plan_async(self, intent: str) -> Plan:
                return Plan(
                    intent=intent,
                    actions=(ProposedAction(type="device.files.info", parameters={}),),
                    notes=("planned by the injected model planner",),
                )

            def plan(self, intent: str) -> Plan:  # a model planner dials: must run off-loop
                raise AssertionError("/plan called a model planner synchronously on the loop")

        original = self.client.app.state.voiceos_planner
        try:
            self.client.app.state.voiceos_planner = _MarkingPlanner()
            body = self.client.post("/plan", json={"intent": "write me a sonnet"}).json()
        finally:
            self.client.app.state.voiceos_planner = original
        self.assertEqual([a["type"] for a in body["actions"]], ["device.files.info"])
        self.assertIn("planned by the injected model planner", body["notes"])


if __name__ == "__main__":
    unittest.main()


def test_a_saved_automation_runs_under_the_standing_policy(tmp_path, monkeypatch) -> None:
    """Found by audit: the automation route built its context without the standing policy.

    `_context` then fell back to an empty policy, which denies everything — so a
    correctly-configured deployment could never run its own saved automation, while the
    same action through `/execute` worked. It failed closed, but it was still wrong.
    """

    from fastapi.testclient import TestClient

    from tests.support import install_policy

    monkeypatch.setenv("ACTIONMESH_AGENT", "1")
    workspace = tmp_path / "ws"
    workspace.mkdir()
    (workspace / "probe.txt").write_text("hello\n", encoding="utf-8")
    monkeypatch.setenv("ACTIONMESH_WORKSPACE_ROOT", str(workspace))
    install_policy(monkeypatch, "device.files.info", "device.files.preview_plan")

    with TestClient(create_app(), client=LOCAL) as client:
        client.post("/consents", json={
            "actor_id": "voiceos-local", "scope": "device.file.list", "max_risk": "high",
        })
        graph = {"nodes": [
            {"node_id": "n", "action": {
                "type": "device.files.info", "parameters": {"path": "probe.txt"}}},
            {"node_id": "end", "node_type": "end", "depends_on": ["n"]},
        ]}
        # The same action through `/execute` works with this policy and consent.
        direct = client.post("/execute", json={"graph": graph, "actor": {"id": "voiceos-local"}}).json()
        assert direct["state"] == "success", direct

        # The automation route must reach the same decision, not a blanket denial.
        created = client.post("/automations", json={
            "name": "probe info", "intent": "inspect a file",
            "steps": [{"label": "inspect the file",
                       "action_type": "device.files.info",
                       "parameters": {"path": "probe.txt"}}],
            "schedule": {"kind": "interval", "seconds": 3600},
        })
        assert created.status_code in {200, 201}, created.text
        workflow_id = created.json().get("workflow_id") or created.json().get("automation_id")
        assert workflow_id
        run = client.post(f"/automations/{workflow_id}/run", json={})
        assert run.status_code == 200, run.text
        body = run.json()
        states = [step.get("state") for step in body.get("steps", [])]
        assert "denied" not in states, f"the standing policy must reach the automation: {body}"


def test_ready_explains_deny_by_default_when_no_policy_is_configured(tmp_path, monkeypatch) -> None:
    # With no policy file the product denies every action. A usable product must say
    # so rather than leaving the operator to guess: /ready reports configured=false and
    # default_decision=deny, and still exposes no way to set policy from a request.
    monkeypatch.delenv("ACTIONMESH_POLICY_FILE", raising=False)
    client = TestClient(create_app(), client=LOCAL)
    policy = client.get("/ready").json()["policy"]
    assert policy["configured"] is False
    assert policy["default_decision"] == "deny"
    assert policy["rule_count"] == 0
    assert "policy" not in policy or "rules" in policy  # shape only, no setter
