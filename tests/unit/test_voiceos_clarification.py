"""IC-2 — conversational clarification through the real message route.

The property under test is that a user never repeats themselves: a request that
stops for a missing fact produces a question, the answer fills *that* fact, and
the original goal resumes. Everything here goes through `POST /voiceos/messages`
with a real conversation store, because the bug this guards against (a pending
question that does not survive the turn) only appears across turns.
"""

from __future__ import annotations

import unittest

from fastapi.testclient import TestClient

from actionmesh.api import create_app

LOCAL = ("127.0.0.1", 45123)

class ClarificationCase(unittest.TestCase):
    def setUp(self) -> None:
        self.app = create_app()
        self.client = TestClient(self.app, client=LOCAL)  # type: ignore[arg-type]

    def say(self, text: str) -> dict:
        response = self.client.post(
            "/voiceos/messages", json={"text": text, "actor": {"id": "user-1"}}
        )
        self.assertEqual(response.status_code, 200, response.text)
        return response.json()

    def pending(self) -> dict | None:
        store = self.app.state.voiceos_store_instance  # type: ignore[attr-defined]
        return store.get_conversation("user-1").pending_goal

class TestAsksForWhatIsMissing(ClarificationCase):
    def test_an_incomplete_message_asks_who(self) -> None:
        answer = self.say("send a message")
        self.assertEqual(answer["kind"], "answer")
        self.assertIn("Who should the message go to?", answer["reply"])
        # Nothing is proposed while a fact is missing.
        self.assertEqual(answer.get("steps") or [], [])

    def test_the_question_is_held_for_the_next_turn(self) -> None:
        self.say("send a message")
        pending = self.pending()
        self.assertIsNotNone(pending)
        assert pending is not None
        self.assertEqual(pending["intent"], "send a message")
        self.assertEqual(pending["field"], "message.send.to")

    def test_a_goal_with_two_gaps_says_so(self) -> None:
        answer = self.say("send a message")
        self.assertIn("1 more thing", answer["reply"])

    def test_unintelligible_text_is_still_unplanned(self) -> None:
        answer = self.say("flurb the wumpus")
        self.assertEqual(answer["kind"], "answer")
        self.assertIsNone(self.pending())

class TestResumesWithoutRepeating(ClarificationCase):
    def test_the_answer_fills_only_the_asked_fact(self) -> None:
        self.say("send a message")
        answer = self.say("mom")
        # The recipient is known now; the body is the next question, not a repeat.
        self.assertIn("What should the message say?", answer["reply"])
        pending = self.pending()
        assert pending is not None
        self.assertEqual(pending["filled.message.send.to"], "mom")
        self.assertEqual(pending["field"], "message.send.message")

    def test_the_third_turn_produces_a_complete_task(self) -> None:
        self.say("send a message")
        self.say("mom")
        answer = self.say("running late")
        self.assertEqual(answer["kind"], "task")
        self.assertTrue(answer.get("session_id"))
        # The question is spent once the goal is complete.
        self.assertIsNone(self.pending())

    def test_the_proposal_carries_the_collected_facts(self) -> None:
        self.say("send a message")
        self.say("mom")
        answer = self.say("running late")
        store = self.app.state.voiceos_store_instance  # type: ignore[attr-defined]
        session = store.get_session(answer["session_id"])
        self.assertIsNotNone(session)
        assert session is not None
        self.assertEqual(len(session.steps), 1)
        step = session.steps[0]
        self.assertEqual(step.action_type, "message.send")
        self.assertEqual(step.parameters["to"], "mom")
        self.assertEqual(step.parameters["message"], "running late")

class TestDoesNotSwallowNewCommands(ClarificationCase):
    def test_a_clear_command_abandons_the_pending_question(self) -> None:
        self.say("send a message")
        self.say("clear")
        self.assertIsNone(self.pending())

    def test_a_long_sentence_is_not_taken_as_an_answer(self) -> None:
        # A reply that is obviously a new request must not be forced into a slot.
        self.say("send a message")
        self.say(
            "please open the calculator and then check whether the process is "
            "running on this machine right now for me"
        )
        self.assertIsNone(self.pending())

class TestPersistence(unittest.TestCase):
    def test_a_pending_question_survives_a_round_trip(self) -> None:
        # The bug this guards: a field that is not in to_dict/from_dict is silently
        # dropped on save, so the next turn has no question to answer.
        from actionmesh.voiceos.models import Conversation

        conversation = Conversation(
            actor_id="user-1",
            pending_goal={"intent": "send a message", "field": "message.send.to"},
        )
        restored = Conversation.from_dict(conversation.to_dict())
        self.assertEqual(restored.pending_goal, conversation.pending_goal)

    def test_an_absent_pending_goal_restores_as_none(self) -> None:
        from actionmesh.voiceos.models import Conversation

        self.assertIsNone(Conversation.from_dict({"actor_id": "x"}).pending_goal)

if __name__ == "__main__":
    unittest.main()
