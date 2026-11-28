"""GoalGuard — a successful action must never become a satisfied goal.

The single property that matters: a step reporting success is not evidence about the
goal. These tests hold that line from several directions, and pin the intermediate
states so "partly observed" cannot be read as "fine".
"""

from __future__ import annotations

import unittest

from actionmesh.voiceos.goalguard import (
    ConditionObservation,
    GoalOutcome,
    evaluate,
)
from actionmesh.voiceos.models import GoalBinding

APP = {"kind": "app_running", "description": "Calculator is running",
       "action_type": "device.app.launch_native"}
FILE = {"kind": "file_exists", "description": "notes.txt exists",
        "action_type": "device.files.write"}
CALL = {"kind": "action_succeeded", "description": "message.send reported success",
        "action_type": "message.send"}


def _goal(*conditions: dict) -> GoalBinding:
    return GoalBinding(intent="do a thing", success=tuple(conditions))


class TestSuccessIsNotSatisfaction(unittest.TestCase):
    def test_an_action_success_observation_does_not_meet_an_app_goal(self) -> None:
        # The failure this module exists for: the launch returned ok, so the goal
        # looks met. It is not — the app has not been observed running.
        verdict = evaluate(_goal(APP), (ConditionObservation("action_succeeded", holds=True),))
        self.assertIs(verdict.outcome, GoalOutcome.UNKNOWN)
        self.assertFalse(verdict.met)

    def test_no_observation_at_all_is_unknown(self) -> None:
        self.assertIs(evaluate(_goal(APP), ()).outcome, GoalOutcome.UNKNOWN)

    def test_no_bound_goal_is_unknown(self) -> None:
        self.assertIs(evaluate(None, (ConditionObservation("app_running", holds=True),)).outcome,
                      GoalOutcome.UNKNOWN)

    def test_a_goal_with_no_conditions_is_unknown(self) -> None:
        # A condition set that could confirm anything confirms nothing.
        self.assertIs(evaluate(_goal(), (ConditionObservation("app_running", True),)).outcome,
                      GoalOutcome.UNKNOWN)


class TestTheRealConditionDecides(unittest.TestCase):
    def test_a_positive_observation_of_the_goal_condition_meets_it(self) -> None:
        verdict = evaluate(_goal(APP), (ConditionObservation("app_running", True, source="ps"),))
        self.assertIs(verdict.outcome, GoalOutcome.MET)
        self.assertTrue(verdict.met)

    def test_a_negative_observation_violates_it(self) -> None:
        verdict = evaluate(_goal(APP), (ConditionObservation("app_running", False, source="ps"),))
        self.assertIs(verdict.outcome, GoalOutcome.VIOLATED)
        self.assertFalse(verdict.met)

    def test_every_condition_must_hold(self) -> None:
        verdict = evaluate(
            _goal(APP, FILE),
            (ConditionObservation("app_running", True), ConditionObservation("file_exists", False)),
        )
        self.assertIs(verdict.outcome, GoalOutcome.VIOLATED)

    def test_one_condition_observed_among_several_is_partial_not_met(self) -> None:
        verdict = evaluate(_goal(APP, FILE), (ConditionObservation("app_running", True),))
        self.assertIs(verdict.outcome, GoalOutcome.PARTIAL)
        self.assertFalse(verdict.met)
        self.assertFalse(verdict.answered)

    def test_an_unrelated_observation_is_ignored(self) -> None:
        verdict = evaluate(_goal(APP), (ConditionObservation("file_exists", True),))
        self.assertIs(verdict.outcome, GoalOutcome.UNKNOWN)
        self.assertIn("no observation", verdict.checked[0]["reason"])

    def test_conflicting_observations_of_one_condition_do_not_hold(self) -> None:
        verdict = evaluate(
            _goal(APP),
            (ConditionObservation("app_running", True, source="ps"),
             ConditionObservation("app_running", False, source="window-list")),
        )
        # Two observers disagreeing is not a pass. The stricter reading wins, and the
        # contradiction is visible in the checked record rather than averaged away.
        self.assertIs(verdict.outcome, GoalOutcome.VIOLATED)
        self.assertEqual(set(verdict.checked[0]["sources"]), {"ps", "window-list"})


class TestItReportsWhatItChecked(unittest.TestCase):
    def test_the_verdict_names_each_condition_and_its_state(self) -> None:
        verdict = evaluate(_goal(APP, FILE), (ConditionObservation("app_running", True, source="ps"),))
        kinds = [item["kind"] for item in verdict.checked]
        self.assertEqual(kinds, ["app_running", "file_exists"])
        self.assertTrue(verdict.checked[0]["answered"])
        self.assertFalse(verdict.checked[1]["answered"])
        self.assertIsNone(verdict.checked[1]["holds"])

    def test_the_dict_carries_no_authorisation(self) -> None:
        out = evaluate(_goal(APP), (ConditionObservation("app_running", True),)).as_dict()
        for forbidden in ("allow", "grant", "approval", "permission"):
            self.assertNotIn(forbidden, out)


if __name__ == "__main__":
    unittest.main()
