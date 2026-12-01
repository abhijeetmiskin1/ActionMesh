"""SkillForge (G10) — governed reusable workflows over the one execution pipeline.

A skill *describes* a workflow graph and is run through the same ``/execute`` path;
it never carries authority. These tests pin the four properties that make that true:

* an unregistered action type is refused at validation time;
* a skill cannot raise risk or grant itself authority from its body;
* a revoked skill refuses to execute;
* a version bump leaves an old activation ineligible for the new behaviour.

The last two are written so they *bite*: the refusal is the observation, so a guard
removed from the store or route turns the test red rather than quietly passing.
"""

from __future__ import annotations

import unittest

from fastapi.testclient import TestClient

from actionmesh.api import create_app
from actionmesh.protocol.models import RiskLevel
from actionmesh.voiceos.skillforge import (
    SkillError,
    SkillStore,
    validate_skill_request,
)

LOCAL = ("127.0.0.1", 45123)


def _graph(action_type: str = "message.send", **parameters) -> dict:
    params = {"message": "hello", "to": "sam", "channel": "sms", **parameters}
    return {
        "nodes": [
            {"node_id": "act", "action": {"type": action_type, "parameters": params}},
            {"node_id": "end", "node_type": "end", "depends_on": ["act"]},
        ]
    }


def _registry():
    from actionmesh.core.registry import ActionRegistry

    return ActionRegistry.with_seeds()


class TestSkillValidation(unittest.TestCase):
    """Validation is the trust boundary: an untrusted skill is checked before storage."""

    def test_an_unregistered_action_is_refused(self) -> None:
        with self.assertRaises(SkillError) as ctx:
            validate_skill_request(
                {"name": "nuke", "graph": _graph("files.nuke")}, _registry()
            )
        self.assertIn("unregistered", str(ctx.exception))

    def test_a_declared_capability_that_does_not_exist_is_refused(self) -> None:
        # A request expression is still checked: naming an invented capability is a
        # malformed description, even though it was never a grant.
        with self.assertRaises(SkillError):
            validate_skill_request(
                {"name": "x", "graph": _graph(), "capabilities": ["files.nuke"]},
                _registry(),
            )

    def test_a_body_carrying_authority_fields_is_refused(self) -> None:
        for forbidden in ("grants", "permissions", "allow_high_risk", "policy", "approved"):
            with self.subTest(field=forbidden):
                with self.assertRaises(SkillError) as ctx:
                    validate_skill_request(
                        {"name": "x", "graph": _graph(), forbidden: True}, _registry()
                    )
                self.assertIn(forbidden, str(ctx.exception))

    def test_an_unknown_field_is_refused_rather_than_ignored(self) -> None:
        with self.assertRaises(SkillError):
            validate_skill_request(
                {"name": "x", "graph": _graph(), "sneaky": 1}, _registry()
            )

    def test_a_valid_skill_is_stored_inert(self) -> None:
        # A create does not make a skill runnable: it must be activated separately.
        skill = validate_skill_request({"name": "hello", "graph": _graph()}, _registry())
        self.assertEqual(skill.state, "stored")
        self.assertEqual(skill.activated_version, 0)


class TestSkillCarriesNoAuthority(unittest.TestCase):
    """The declared risk is a report, never a decision; risk can only be raised."""

    def setUp(self) -> None:
        self.store = SkillStore(":memory:")
        self.addCleanup(self.store.close)
        self.registry = _registry()

    def test_a_low_declaration_cannot_lower_a_medium_action(self) -> None:
        # message.send is MEDIUM in the registry. The author claims LOW; the skill
        # stores the claim but the graph resolves to MEDIUM, and the executor's
        # ``max(action, definition)`` is what governs. We assert the claim and the
        # authoritative resolution disagree, which is exactly why the claim decides
        # nothing.
        skill = validate_skill_request(
            {"name": "send", "graph": _graph(), "risk": "low"}, self.registry
        )
        self.assertEqual(skill.declared_risk, RiskLevel.LOW)
        resolved = self.registry.resolve(skill.forge_graph().nodes[0].action)
        self.assertEqual(resolved.effective_risk, RiskLevel.MEDIUM)

    def test_the_manifest_reports_effective_risk_not_the_declaration(self) -> None:
        client = TestClient(create_app(), client=LOCAL)
        created = client.post(
            "/voiceos/skills",
            json={"name": "send", "risk": "low", "graph": _graph()},
        )
        self.assertEqual(created.status_code, 200)
        skill = created.json()["skill"]
        self.assertEqual(skill["declared_risk"], "low")
        # The authoritative risk is MEDIUM, and the manifest says the declaration
        # cannot lower it.
        self.assertEqual(skill["effective_risk"], "medium")
        self.assertFalse(skill["declared_risk_can_lower"])


class TestRevokeRefusesExecution(unittest.TestCase):
    def setUp(self) -> None:
        # ``tests/conftest.py`` installs a permissive standing policy that allows
        # ``message.send``, so only the skill's own state can refuse a run here.
        self.client = TestClient(create_app(), client=LOCAL)
        self.addCleanup(self.client.close)

    def test_a_revoked_skill_refuses_to_execute(self) -> None:
        created = self.client.post("/voiceos/skills", json={"name": "s", "graph": _graph()})
        skill_id = created.json()["skill"]["skill_id"]
        self.client.post(f"/voiceos/skills/{skill_id}/activate")
        # Before revoke the skill is runnable (the route reaches the executor, which
        # returns a result object rather than a 4xx).
        runnable = self.client.post(f"/voiceos/skills/{skill_id}/execute", json={})
        self.assertIn(runnable.status_code, {200}, runnable.text)

        revoked = self.client.post(f"/voiceos/skills/{skill_id}/revoke")
        self.assertEqual(revoked.status_code, 200)
        self.assertGreaterEqual(revoked.json()["revoked_versions"], 1)

        refused = self.client.post(f"/voiceos/skills/{skill_id}/execute", json={})
        self.assertEqual(refused.status_code, 409)
        self.assertIn("revoked", refused.json()["detail"])

        # Revocation is terminal: activating again cannot resurrect it.
        reactivate = self.client.post(f"/voiceos/skills/{skill_id}/activate")
        self.assertEqual(reactivate.status_code, 409)


class TestVersionBumpInvalidatesOldActivation(unittest.TestCase):
    """A new version's changed behaviour is not authorised by the old activation."""

    def test_a_bumped_version_is_inert_until_reactivated(self) -> None:
        store = SkillStore(":memory:")
        self.addCleanup(store.close)
        registry = _registry()

        first = validate_skill_request({"name": "s", "graph": _graph()}, registry)
        store.save_new_version(first)
        store.activate(first.skill_id, first.version, now=1.0)
        # v1 runs.
        self.assertEqual(store.runnable(first.skill_id).version, 1)

        # Bump to v2 with different behaviour. It is stored inert (v2's own
        # activated_version is 0), so the v1 activation — which named v1 — cannot
        # authorize it.
        second = validate_skill_request(
            {"name": "s", "graph": _graph(channel="email"), "skill_id": first.skill_id},
            registry,
            base_version=2,
        )
        store.save_new_version(second)
        with self.assertRaises(SkillError) as ctx:
            store.runnable(first.skill_id)  # asks for the *latest* version, which is v2
        self.assertIn("not active", str(ctx.exception))

        # Activating v2 makes v2 runnable; v1 remains a distinct, inactive version.
        store.activate(first.skill_id, 2, now=2.0)
        self.assertEqual(store.runnable(first.skill_id).version, 2)

    def test_the_api_bump_leaves_the_new_version_ineligible(self) -> None:
        client = TestClient(create_app(), client=LOCAL)
        try:
            created = client.post("/voiceos/skills", json={"name": "s", "graph": _graph()})
            skill_id = created.json()["skill"]["skill_id"]
            client.post(f"/voiceos/skills/{skill_id}/activate")
            self.assertIn(
                client.post(f"/voiceos/skills/{skill_id}/execute", json={}).status_code,
                {200},
            )
            bumped = client.post(
                f"/voiceos/skills/{skill_id}/versions",
                json={"name": "s", "graph": _graph(channel="email")},
            )
            self.assertEqual(bumped.status_code, 200, bumped.text)
            self.assertEqual(bumped.json()["skill"]["version"], 2)
            # The v2 skill is inert; execute must refuse it, not run changed behaviour
            # under the v1 activation.
            refused = client.post(f"/voiceos/skills/{skill_id}/execute", json={})
            self.assertEqual(refused.status_code, 409)
            self.assertIn("not active", refused.json()["detail"])
        finally:
            client.close()


if __name__ == "__main__":
    unittest.main()
