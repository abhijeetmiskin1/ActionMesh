"""IntentCompiler — a sentence becomes a typed goal, or a useful question.

The properties worth pinning are the ones that stop the compiler from guessing:

* an incomplete request produces a question, never an invented detail;
* a placeholder word is not a value ("a meeting" is not an event title);
* success conditions are only stated where the system can observe them;
* a compiled goal carries no authority — it cannot grant, approve or name a risk;
* budgets stop work from expanding without limit.
"""

from __future__ import annotations

import unittest

from actionmesh.core.intent_compiler import (
    KNOWN_CONDITIONS,
    GoalState,
    IntentCompiler,
)
from actionmesh.core.planner import ProposedAction, RuleBasedPlanner


def compiler(**kwargs: object) -> IntentCompiler:
    return IntentCompiler(RuleBasedPlanner(), **kwargs)  # type: ignore[arg-type]

class TestClarification(unittest.TestCase):
    def test_a_complete_request_is_ready(self) -> None:
        goal = compiler().compile("tell bob: running late")
        self.assertIs(goal.state, GoalState.READY)
        self.assertEqual(goal.actions[0].type, "message.send")
        self.assertEqual(goal.actions[0].parameters["to"], "bob")

    def test_a_message_with_no_recipient_asks_who(self) -> None:
        # The planner needs the complete request. The compiler must recognise the
        # *kind* of goal and ask, rather than reporting that nothing matched.
        goal = compiler().compile("send a message")
        self.assertIs(goal.state, GoalState.NEEDS_CLARIFICATION)
        fields = [item.field for item in goal.missing]
        self.assertIn("message.send.to", fields)
        self.assertEqual(goal.missing[0].question, "Who should the message go to?")

    def test_a_reminder_with_no_text_asks_what(self) -> None:
        goal = compiler().compile("set a reminder")
        self.assertIs(goal.state, GoalState.NEEDS_CLARIFICATION)
        self.assertIn("reminder.create.text", [m.field for m in goal.missing])

    def test_an_empty_intent_asks_for_one(self) -> None:
        goal = compiler().compile("   ")
        self.assertIs(goal.state, GoalState.UNPLANNED)
        self.assertEqual(goal.missing[0].field, "intent")

    def test_unintelligible_text_is_unplanned_not_guessed(self) -> None:
        goal = compiler().compile("flurb the wumpus")
        self.assertIs(goal.state, GoalState.UNPLANNED)
        self.assertEqual(goal.actions, ())
        self.assertTrue(goal.notes)

    def test_a_recognised_goal_proposes_no_action_until_it_is_complete(self) -> None:
        # Nothing should be executable while a fact is missing; otherwise a caller
        # could run the half-formed proposal and ignore `missing`.
        goal = compiler().compile("send a message")
        self.assertEqual(goal.actions, ())

class TestPlaceholders(unittest.TestCase):
    def test_a_placeholder_is_not_a_value(self) -> None:
        # The planner's grammar happily reads "a meeting" as the event title.
        goal = compiler().compile("schedule a meeting")
        self.assertIs(goal.state, GoalState.NEEDS_CLARIFICATION)
        self.assertIn("calendar.create.title", [m.field for m in goal.missing])

    def test_a_placeholder_is_stripped_from_the_proposal(self) -> None:
        goal = compiler().compile("schedule a meeting")
        for action in goal.actions:
            self.assertNotIn(action.parameters.get("title"), {"a meeting", "meeting"})
        self.assertTrue(any("unfilled" in note for note in goal.notes))

    def test_a_real_value_is_kept(self) -> None:
        goal = compiler().compile("schedule launch review")
        self.assertIs(goal.state, GoalState.READY)
        self.assertEqual(goal.actions[0].parameters["title"], "launch review")

class TestSuccessConditions(unittest.TestCase):
    def test_every_stated_condition_is_one_the_system_can_observe(self) -> None:
        goal = compiler().compile("open calculator")
        self.assertTrue(goal.success)
        for condition in goal.success:
            self.assertIn(condition.kind, KNOWN_CONDITIONS)

    def test_a_capability_without_a_real_observer_falls_back_honestly(self) -> None:
        # "action_succeeded" is weaker than an observation, and is used rather than
        # inventing a condition nothing can check.
        goal = compiler().compile("tell bob: hello")
        self.assertEqual(goal.success[0].kind, "action_succeeded")

    def test_a_url_capable_action_gets_a_real_observer(self) -> None:
        goal = compiler().compile("open calculator")
        self.assertEqual(goal.success[0].kind, "app_running")

class TestAuthority(unittest.TestCase):
    def test_a_compiled_goal_carries_no_authority_fields(self) -> None:
        payload = compiler().compile("tell bob: hi").as_dict()
        for forbidden in ("grants", "permissions", "risk_level", "approved", "policy"):
            self.assertNotIn(forbidden, payload)
            for action in payload["actions"]:
                self.assertNotIn(forbidden, action)

    def test_actions_are_the_planner_own_proposals(self) -> None:
        # The compiler annotates the one planner; it does not re-implement matching.
        goal = compiler().compile("tell bob: hi")
        self.assertIsInstance(goal.actions[0], ProposedAction)

class TestBudgets(unittest.TestCase):
    def test_the_action_budget_stops_a_long_request(self) -> None:
        goal = compiler(max_actions=1).compile("tell bob: one then tell amy: two")
        self.assertEqual(len(goal.actions), 1)
        self.assertTrue(any("left out" in note for note in goal.notes))

    def test_the_budget_is_reported_to_the_caller(self) -> None:
        goal = compiler(max_actions=3).compile("tell bob: hi")
        self.assertEqual(goal.budget.max_actions, 3)

    def test_a_budget_must_be_positive(self) -> None:
        with self.assertRaises(ValueError):
            IntentCompiler(RuleBasedPlanner(), max_actions=0)

class TestConstraints(unittest.TestCase):
    def test_user_constraints_are_recorded_as_uninterpreted(self) -> None:
        # Saying they were applied would be a claim this layer cannot back.
        goal = compiler().compile(
            "tell bob: hi", constraints=("do not send anything",)
        )
        self.assertTrue(any("not interpreted" in note for note in goal.notes))

class TestRegistryAwareness(unittest.TestCase):
    def test_recognition_prefers_a_capability_the_deployment_has(self) -> None:
        # `open an app` can be served by two different capabilities depending on
        # whether an agent is configured; the compiler asks about the one that runs.
        goal = IntentCompiler(
            RuleBasedPlanner(), available=lambda name: name == "system.launch_app"
        ).compile("open an app")
        self.assertTrue(goal.ready or goal.state is GoalState.NEEDS_CLARIFICATION)

if __name__ == "__main__":
    unittest.main()
