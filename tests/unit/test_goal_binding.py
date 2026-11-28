"""IC-3 — a session carries the goal it was compiled for, and success is not assumed.

The whole point of binding a goal is that "the action returned 200" stops being the
definition of done. These tests hold that line in both directions: the goal survives
a save/load, and *nothing* in this layer marks it satisfied — a step succeeding, a
session finishing, a record being read back. Satisfaction has to be earned by an
observation of the goal's own condition, which is not this module's job.
"""

from __future__ import annotations

import unittest

from actionmesh.core.intent_compiler import Budget, CompiledGoal, GoalState, SuccessCondition
from actionmesh.voiceos.models import GoalBinding, TaskSession, TaskStep
from actionmesh.voiceos.reasoning import _bind_goal


class TestGoalBindingIsData(unittest.TestCase):
    def test_a_new_binding_is_unanswered(self) -> None:
        binding = GoalBinding(intent="open calculator")
        self.assertIsNone(binding.satisfied, "nothing has observed this goal")
        self.assertFalse(binding.answered)

    def test_only_a_bool_observes_it(self) -> None:
        # The type is deliberately bool-or-None: a string like "done" would be a
        # claim with no observer behind it.
        restored = GoalBinding.from_dict({"intent": "x", "satisfied": "yes"})
        self.assertIsNone(restored.satisfied)
        self.assertIs(GoalBinding.from_dict({"intent": "x", "satisfied": True}).satisfied, True)
        self.assertIs(GoalBinding.from_dict({"intent": "x", "satisfied": False}).satisfied, False)

    def test_a_round_trip_preserves_everything(self) -> None:
        binding = GoalBinding(
            intent="open calculator",
            state="ready",
            success=({"kind": "app_running", "description": "Calculator is open",
                      "action_type": "device.app.launch_native"},),
            constraints=("do not close other apps",),
            project_id="proj-1",
            device_id="laptop-1",
            satisfied=True,
            evidence="process list shows Calculator",
        )
        restored = GoalBinding.from_dict(binding.as_dict())
        self.assertEqual(restored.as_dict(), binding.as_dict())


class TestSessionCarriesTheGoal(unittest.TestCase):
    def test_the_goal_survives_a_store_round_trip(self) -> None:
        session = TaskSession(
            session_id="task_1", actor_id="u", request="open calculator",
            steps=[TaskStep(index=0, label="Open Calculator",
                            action_type="device.app.launch_native",
                            parameters={"app": "Calculator"})],
            goal=GoalBinding(intent="open calculator", state="ready", device_id="laptop-1"),
        )
        restored = TaskSession.from_dict(session.to_storage())
        self.assertIsNotNone(restored.goal)
        assert restored.goal is not None
        self.assertEqual(restored.goal.intent, "open calculator")
        # The client view carries it too: it is a fact about the request.
        self.assertEqual(session.to_dict()["goal"]["intent"], "open calculator")

    def test_a_session_without_a_compiled_goal_says_so(self) -> None:
        # A template or continuation session really has no goal; an invented one would
        # make "did it succeed" answerable about something the user never asked.
        session = TaskSession(session_id="task_2", actor_id="u", request="template run")
        self.assertIsNone(session.goal)
        self.assertIsNone(TaskSession.from_dict(session.to_storage()).goal)
        self.assertIsNone(session.to_dict()["goal"])

    def test_a_step_succeeding_does_not_answer_the_goal(self) -> None:
        session = TaskSession(
            session_id="task_3", actor_id="u", request="open calculator",
            steps=[TaskStep(index=0, label="Open", action_type="device.app.launch_native")],
            goal=GoalBinding(intent="open calculator"),
        )
        session.steps[0].state = "succeeded"
        session.steps[0].verified = True
        session.status = "succeeded"
        assert session.goal is not None
        self.assertIsNone(
            session.goal.satisfied,
            "an action's state is not an observation of the goal",
        )


class TestBindGoalFromCompiler(unittest.TestCase):
    def test_a_compiled_goal_binds_its_success_conditions(self) -> None:
        compiled = CompiledGoal(
            intent="open calculator",
            state=GoalState.READY,
            success=(SuccessCondition(kind="app_running", description="Calculator is open",
                                      action_type="device.app.launch_native"),),
            budget=Budget(),
        )
        binding = _bind_goal(compiled, "open calculator", "laptop-1")
        assert binding is not None
        self.assertEqual(binding.state, "ready")
        self.assertEqual(binding.device_id, "laptop-1")
        self.assertEqual(binding.success[0]["kind"], "app_running")
        self.assertIsNone(binding.satisfied)

    def test_constraints_are_carried_as_recorded_not_interpreted(self) -> None:
        compiled = CompiledGoal(
            intent="open calculator",
            state=GoalState.READY,
            notes=("constraints were recorded but not interpreted: do not close other apps",),
        )
        binding = _bind_goal(compiled, "open calculator", "")
        assert binding is not None
        self.assertEqual(binding.constraints, ("do not close other apps",))

    def test_no_compiled_goal_binds_nothing(self) -> None:
        self.assertIsNone(_bind_goal(None, "anything", "laptop-1"))


if __name__ == "__main__":
    unittest.main()
