"""INT-001/INT-008 — the arena runs inside the real product flow.

The gap this closes: a supervisor that existed but no mission ever invoked. These
drive the actual message route, so they fail if the wiring is removed.

Two properties are load-bearing and pull against each other:

* a simple request must not consult a panel (cost with no benefit);
* a genuine question must consult one, and say so when it could not.
"""

from __future__ import annotations

import unittest

from fastapi.testclient import TestClient

from actionmesh.api import create_app

LOCAL = ("127.0.0.1", 45123)


class ArenaCase(unittest.TestCase):
    def setUp(self) -> None:
        self.app = create_app()
        self.client = TestClient(self.app, client=LOCAL)  # type: ignore[arg-type]

    def say(self, text: str, actor: str = "u") -> dict:
        response = self.client.post(
            "/voiceos/messages", json={"text": text, "actor": {"id": actor}}
        )
        self.assertEqual(response.status_code, 200, response.text)
        return response.json()


class TestSimpleStaysLightweight(ArenaCase):
    def test_opening_an_app_never_consults_the_arena(self) -> None:
        answer = self.say("open Calculator")
        self.assertNotIn("investigation", answer["reply"].lower())
        self.assertFalse(any("Consulted" in note for note in answer.get("notes") or []))

    def test_a_lookup_never_consults_the_arena(self) -> None:
        answer = self.say("what is running")
        self.assertNotIn("investigation", answer["reply"].lower())


class TestRealQuestionsConsult(ArenaCase):
    def test_an_unmapped_diagnostic_consults_and_says_it_could_not(self) -> None:
        # No model is configured in this test app, so the honest outcome is "I could
        # not investigate" — not silence, which would read as "found nothing".
        answer = self.say("why did the deployment break")
        self.assertIn("investigation", answer["reply"].lower())
        self.assertIn("could not investigate", answer["reply"])

    def test_the_consultation_returns_no_steps(self) -> None:
        # A finding is not a plan. If a specialist's text ever became a step, this
        # would carry a session.
        answer = self.say("investigate the payment service failure")
        self.assertEqual(answer.get("session_id") or "", "")
        self.assertFalse(answer.get("ran"))

    def test_a_request_that_already_explains_itself_is_not_overridden(self) -> None:
        # The "reads not registered" branch gives a better answer than "I could not
        # map that", so the arena must not pre-empt it.
        answer = self.say("why did the build fail")
        self.assertNotIn("investigation", answer["reply"].lower())
        self.assertIn("does not register", answer["reply"])


class TestWithAModel(ArenaCase):
    def test_the_arena_reaches_the_routed_provider(self) -> None:
        # Wire a fake provider on the app, exactly where the real one lives, and check
        # that a consultation reaches it. This proves the specialist goes *through*
        # the provider seam rather than around it.
        seen: list[str] = []

        class FakeProvider:
            name = "desktop"

            def propose(self, request: str):
                seen.append(request)
                return {"hypotheses": ["the service has no port bound"]}

        self.app.state.voiceos_provider = FakeProvider()
        reasoner = self.app.state.voiceos_reasoner("")
        self.assertIsNotNone(reasoner.specialist_ask)
        answer = self.say("why did the deployment break")
        self.assertIn("investigation", answer["reply"].lower())
        self.assertIn("no port bound", answer["reply"])
        self.assertTrue(seen, "the specialist must reach the provider seam")


if __name__ == "__main__":
    unittest.main()
