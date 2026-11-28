"""IC-4 — replanning reacts to an observation, is bounded, and cannot widen a plan.

The three ways this feature could go wrong, each held shut by a test here:

* it runs forever (an unbounded loop patching a plan that keeps not working);
* it reacts to the *plan* rather than to what was observed (re-planning because the
  user's words matched a pattern, not because the world contradicted an assumption);
* it grants itself something (a replanned step inventing a capability or a permission).
"""

from __future__ import annotations

import unittest

from actionmesh.voiceos.models import GoalBinding, TaskSession, TaskStep
from actionmesh.voiceos.replanning import MAX_REPLANS, apply, replan_after


def _session(*steps: TaskStep, goal: GoalBinding | None = None) -> TaskSession:
    return TaskSession(
        session_id="task_r", actor_id="u", request="stop the dev server",
        steps=list(steps),
        goal=goal if goal is not None else GoalBinding(intent="stop the dev server"),
    )


def _step(index: int, *, state: str = "pending", observed: dict | None = None) -> TaskStep:
    return TaskStep(
        index=index, label=f"step {index}", action_type="process.stop",
        state=state, observed=observed or {},
    )


class TestItReactsToObservation(unittest.TestCase):
    def test_an_already_satisfied_observation_drops_the_dependent_steps(self) -> None:
        stopped = _step(0, state="succeeded", observed={"message": "server was not running"})
        verify = _step(1)
        session = _session(stopped, verify)
        decision = replan_after(session, stopped, budget_remaining=MAX_REPLANS)
        self.assertTrue(decision.changed)
        self.assertEqual(decision.dropped, (1,))
        self.assertIn("not running", decision.reason.lower())

    def test_an_ordinary_success_changes_nothing(self) -> None:
        # The server was running and is now stopped: the plan is tracking the world,
        # so there is nothing to revise and no allowance is spent.
        done = _step(0, state="succeeded", observed={"message": "server stopped"})
        session = _session(done, _step(1))
        decision = replan_after(session, done, budget_remaining=MAX_REPLANS)
        self.assertFalse(decision.changed)
        self.assertEqual(decision.spent, MAX_REPLANS, "no change spends nothing")

    def test_a_failed_step_does_not_trigger_a_replan(self) -> None:
        # A failure is the caller's stop condition, not a license to re-plan around it.
        failed = _step(0, state="failed", observed={"error": "already running"})
        session = _session(failed, _step(1))
        self.assertFalse(replan_after(session, failed, budget_remaining=MAX_REPLANS).changed)

    def test_only_observed_values_are_read(self) -> None:
        # The phrase "not running" is in the request, but not in the observation, so a
        # step that merely succeeded normally must not be treated as already-done.
        done = _step(0, state="succeeded", observed={"message": "done"})
        session = _session(done, _step(1))
        session.request = "stop the server that is not running"
        self.assertFalse(replan_after(session, done, budget_remaining=MAX_REPLANS).changed)


class TestItIsBounded(unittest.TestCase):
    def test_no_replans_left_means_no_change(self) -> None:
        stopped = _step(0, state="succeeded", observed={"message": "already open"})
        session = _session(stopped, _step(1))
        decision = replan_after(session, stopped, budget_remaining=0)
        self.assertFalse(decision.changed)
        self.assertIn("no replans remain", decision.reason)

    def test_each_change_spends_one_and_the_allowance_runs_out(self) -> None:
        session = _session(
            _step(0, state="succeeded", observed={"message": "already exists"}),
            _step(1),
        )
        first = replan_after(session, session.steps[0], budget_remaining=MAX_REPLANS)
        apply(session, first)
        self.assertEqual(session.replans_spent, 1)
        # A second observation with the allowance spent is refused, not acted on.
        second = replan_after(
            session, session.steps[0], budget_remaining=MAX_REPLANS - session.replans_spent
        )
        # The later step is already skipped, so nothing more to drop; the point is the
        # counter cannot exceed the bound across a run.
        self.assertLessEqual(session.replans_spent + (1 if second.changed else 0), MAX_REPLANS)

    def test_the_spent_count_survives_a_store_round_trip(self) -> None:
        session = _session(
            _step(0, state="succeeded", observed={"message": "not running"}),
            _step(1),
        )
        apply(session, replan_after(session, session.steps[0], budget_remaining=MAX_REPLANS))
        restored = TaskSession.from_dict(session.to_storage())
        self.assertEqual(restored.replans_spent, 1)
        self.assertEqual(len(restored.replan_notes), 1)


class TestItCannotWiden(unittest.TestCase):
    def test_a_replan_only_skips_never_runs(self) -> None:
        stopped = _step(0, state="succeeded", observed={"message": "already stopped"})
        later = _step(1)
        session = _session(stopped, later)
        apply(session, replan_after(session, stopped, budget_remaining=MAX_REPLANS))
        self.assertEqual(later.state, "skipped")
        self.assertEqual(later.execution_id, "", "a skipped step ran nothing")

    def test_the_bound_goal_is_not_answered_by_a_replan(self) -> None:
        stopped = _step(0, state="succeeded", observed={"message": "already stopped"})
        session = _session(stopped, _step(1))
        apply(session, replan_after(session, stopped, budget_remaining=MAX_REPLANS))
        assert session.goal is not None
        self.assertIsNone(
            session.goal.satisfied,
            "dropping steps is not evidence the goal was met",
        )

    def test_a_session_without_a_goal_is_not_replanned(self) -> None:
        stopped = _step(0, state="succeeded", observed={"message": "already stopped"})
        session = _session(stopped, _step(1))
        session.goal = None
        self.assertFalse(replan_after(session, stopped, budget_remaining=MAX_REPLANS).changed)

    def test_the_dropped_step_is_not_re_run_by_a_second_decision(self) -> None:
        stopped = _step(0, state="succeeded", observed={"message": "already stopped"})
        later = _step(1)
        session = _session(stopped, later)
        apply(session, replan_after(session, stopped, budget_remaining=MAX_REPLANS))
        again = replan_after(session, stopped, budget_remaining=MAX_REPLANS - 1)
        layered = tuple(
            step for step in session.steps if step.index > stopped.index and not step.settled
        )
        self.assertFalse(again.changed or landed(again, layered), "no second drop is possible")


def landed(decision, later) -> bool:
    """True if the decision names a later step that is still unsettled."""
    return any(step.index in decision.dropped for step in later)


if __name__ == "__main__":
    unittest.main()
