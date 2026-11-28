"""AgentArena supervisor — adaptive selection, ordered execution, durable state.

Three properties matter and each has its own group here: a simple task must not fan
out into nine agents, dependencies must actually order a run, and a restart must not
re-run a specialist whose outcome is unknown.
"""

from __future__ import annotations

import unittest

from actionmesh.voiceos.arena import Claim, Role
from actionmesh.voiceos.arena_supervisor import (
    ArenaRun,
    RunState,
    SpecialistRun,
    order,
    reconcile,
    run_arena,
    select,
)
from actionmesh.voiceos.mission_budget import MissionBudget, MissionLimits


class TestSelectionIsMinimal(unittest.TestCase):
    def test_a_task_with_no_stated_need_runs_one_role(self) -> None:
        chosen = select(())
        self.assertEqual([spec.role for spec in chosen], [Role.PLANNER])

    def test_one_need_does_not_activate_everything(self) -> None:
        chosen = select(("planning",))
        self.assertEqual([spec.role for spec in chosen], [Role.PLANNER])

    def test_diagnosis_pulls_in_the_explorer_it_depends_on(self) -> None:
        roles = [spec.role for spec in select(("diagnosis",))]
        self.assertIn(Role.DIAGNOSTICIAN, roles)
        self.assertIn(Role.EXPLORER, roles, "the diagnostician needs something to read")

    def test_an_unknown_need_does_not_fan_out(self) -> None:
        # A client naming a situation this build does not know must not cause a run of
        # all nine roles; the minimum is what an unrecognised request gets.
        self.assertEqual([spec.role for spec in select(("nonsense",))], [Role.PLANNER])

    def test_more_needs_add_roles_but_only_the_relevant_ones(self) -> None:
        roles = {spec.role for spec in select(("diagnosis", "verification"))}
        self.assertEqual(roles, {Role.PLANNER, Role.EXPLORER, Role.DIAGNOSTICIAN,
                                 Role.VERIFIER})


class TestDependencyOrdering(unittest.TestCase):
    def test_a_dependency_runs_in_an_earlier_layer(self) -> None:
        layers = order(select(("diagnosis",)))
        positions = {spec.role: index for index, layer in enumerate(layers) for spec in layer}
        self.assertLess(positions[Role.EXPLORER], positions[Role.DIAGNOSTICIAN])

    def test_a_role_with_no_dependencies_is_in_an_early_layer(self) -> None:
        layers = order(select(("planning", "external")))
        first = {spec.role for spec in layers[0]}
        self.assertIn(Role.PLANNER, first)

    def test_ordering_never_loses_a_role(self) -> None:
        specs = select(("diagnosis", "verification", "arbitration"))
        placed = [spec.role for layer in order(specs) for spec in layer]
        self.assertEqual(sorted(placed), sorted(spec.role for spec in specs))


class TestRunExecution(unittest.TestCase):
    def _run(self, needs=("diagnosis",), specialists=None, budget=None) -> ArenaRun:
        arena = ArenaRun(mission="m", needs=needs)
        for spec in select(needs):
            arena.runs.append(SpecialistRun(role=spec.role))
        return run_arena(
            arena, request="why did it fail",
            specialists=specialists or {
                Role.EXPLORER: lambda _r: (Claim(Role.EXPLORER, "found a log", ("log:1",)),),
                Role.DIAGNOSTICIAN: lambda _r: (Claim(Role.DIAGNOSTICIAN, "it crashed", ("log:1",)),),
                Role.PLANNER: lambda _r: (),
            },
            budget=budget,
        )

    def test_every_selected_role_runs_and_claims_are_arbitrated(self) -> None:
        arena = self._run()
        states = {item.role: item.state for item in arena.runs}
        self.assertTrue(all(state is RunState.DONE for state in states.values()))
        # Two distinct findings, so two resolutions — the arena does not merge
        # different statements into one.
        self.assertEqual(len(arena.resolutions), 2)
        self.assertTrue(all(item.evidence == ("log:1",) for item in arena.resolutions))

    def test_a_specialist_that_raises_does_not_silence_the_others(self) -> None:
        def explode(_request: str):
            raise RuntimeError("boom")

        arena = self._run(specialists={
            Role.EXPLORER: explode,
            Role.DIAGNOSTICIAN: lambda _r: (Claim(Role.DIAGNOSTICIAN, "it crashed", ("log:1",)),),
            Role.PLANNER: lambda _r: (),
        })
        explorer = arena.run_for(Role.EXPLORER)
        diagnostician = arena.run_for(Role.DIAGNOSTICIAN)
        assert explorer is not None and diagnostician is not None
        self.assertIs(explorer.state, RunState.FAILED)
        self.assertIn("RuntimeError", explorer.error)
        self.assertIs(diagnostician.state, RunState.DONE)

    def test_a_role_with_no_implementation_is_skipped_not_invented(self) -> None:
        arena = self._run(specialists={Role.EXPLORER: lambda _r: ()})
        diagnostician = arena.run_for(Role.DIAGNOSTICIAN)
        assert diagnostician is not None
        self.assertIs(diagnostician.state, RunState.SKIPPED)
        self.assertIn("no implementation", diagnostician.error)

    def test_a_cancelled_arena_runs_nothing(self) -> None:
        arena = ArenaRun(mission="m", needs=("diagnosis",), cancelled=True)
        for spec in select(("diagnosis",)):
            arena.runs.append(SpecialistRun(role=spec.role))
        called = []
        run_arena(arena, request="x", specialists={
            spec.role: (lambda _r: called.append(1) or ()) for spec in select(("diagnosis",))
        })
        self.assertEqual(called, [])
        self.assertTrue(all(item.state is RunState.CANCELLED for item in arena.runs))

    def test_the_deadline_stops_further_roles(self) -> None:
        arena = ArenaRun(mission="m", needs=("diagnosis",), deadline=10.0)
        for spec in select(("diagnosis",)):
            arena.runs.append(SpecialistRun(role=spec.role))
        # The clock is already past the deadline when the run starts.
        run_arena(
            arena, request="x",
            specialists={spec.role: (lambda _r: ()) for spec in select(("diagnosis",))},
            now=lambda: 20.0,
        )
        self.assertTrue(all(item.state is RunState.CANCELLED for item in arena.runs))

    def test_the_mission_budget_bounds_the_arena(self) -> None:
        budget = MissionBudget(MissionLimits(max_calls=1))
        arena = self._run(needs=("diagnosis",), budget=budget)
        done = [item for item in arena.runs if item.state is RunState.DONE]
        skipped = [item for item in arena.runs if item.state is RunState.SKIPPED]
        self.assertEqual(len(done), 1, "only the first role could afford a call")
        self.assertEqual(len(skipped), len(select(("diagnosis",))) - 1)
        self.assertIn("budget", skipped[0].error)


class TestRestartReconciliation(unittest.TestCase):
    def test_an_interrupted_specialist_is_not_re_run(self) -> None:
        # Its claims may already have been produced; re-running could make the arena
        # count one finding twice, which is the error arbitration exists to prevent.
        arena = ArenaRun(mission="m")
        arena.runs.append(SpecialistRun(role=Role.DIAGNOSTICIAN, state=RunState.RUNNING))
        notes = reconcile(arena)
        self.assertIs(arena.runs[0].state, RunState.FAILED)
        self.assertIn("not re-run", notes[0])
        # A second reconcile does nothing further.
        self.assertFalse(reconcile(arena))

    def test_a_pending_specialist_of_a_cancelled_mission_is_cancelled(self) -> None:
        arena = ArenaRun(mission="m", cancelled=True)
        arena.runs.append(SpecialistRun(role=Role.EXPLORER, state=RunState.PENDING))
        reconcile(arena)
        self.assertIs(arena.runs[0].state, RunState.CANCELLED)

    def test_a_finished_specialist_is_left_alone(self) -> None:
        arena = ArenaRun(mission="m")
        arena.runs.append(SpecialistRun(role=Role.PLANNER, state=RunState.DONE))
        self.assertFalse(reconcile(arena))
        self.assertIs(arena.runs[0].state, RunState.DONE)


class TestDurability(unittest.TestCase):
    def test_an_arena_round_trips_with_its_claims_and_states(self) -> None:
        arena = ArenaRun(mission="m", needs=("diagnosis",), deadline=5.0)
        arena.runs.append(SpecialistRun(
            role=Role.DIAGNOSTICIAN, state=RunState.DONE,
            claims=(Claim(Role.DIAGNOSTICIAN, "it crashed", ("log:1",)),),
            notes=("read one log",),
        ))
        restored = ArenaRun.from_dict(arena.as_dict())
        self.assertEqual(restored.mission, "m")
        self.assertEqual(restored.runs[0].state, RunState.DONE)
        self.assertEqual(restored.runs[0].claims[0].evidence, ("log:1",))
        self.assertEqual(restored.deadline, 5.0)

    def test_an_unknown_role_in_stored_state_does_not_crash_the_load(self) -> None:
        restored = ArenaRun.from_dict({"mission": "m", "runs": [{"role": "ghost"}]})
        self.assertEqual(len(restored.runs), 1)


if __name__ == "__main__":
    unittest.main()
