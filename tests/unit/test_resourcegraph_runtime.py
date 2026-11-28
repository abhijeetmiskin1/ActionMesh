"""ResourceGraph population and dependency-aware recovery.

The failure modes these hold shut:

* a graph that is empty, so "what depends on this service" has no answer;
* a guessed dependency being counted as a fact and blocking a repair;
* a repair dispatched for a service whose declared dependency is down, spending the
  attempt on something that could not have helped;
* the graph being a second copy of the registries rather than a view over them.
"""

from __future__ import annotations

import asyncio
import tempfile
import unittest
from pathlib import Path

from actionmesh.core.resourcegraph import Provenance, RelationKind
from actionmesh.voiceos.continuum_mission import Lifecycle, Mission, RecoveryPolicy, Verdict
from actionmesh.voiceos.coordinator import ObservationResult
from actionmesh.voiceos.mission_store import MissionStore
from actionmesh.voiceos.project_goals import ProjectGoalStore
from actionmesh.voiceos.recovery import Proposal, RecoveryRunner, RecoveryState
from actionmesh.voiceos.resourcegraph import (
    blocking_dependency,
    edges_for_services,
    observed_service_states,
    population,
)


class TestTheGraphIsPopulatedFromRegistrations(unittest.TestCase):
    def setUp(self) -> None:
        self.dir = tempfile.mkdtemp(prefix="rgraph-")
        self.store = ProjectGoalStore(str(Path(self.dir, "p.db")))
        self.project = self.store.register_project(
            name="demo", root="proj", kind="folder", kinds=[], scripts=[],
            owner_id="voiceos-local",
        )
        self.project_id = self.project["project_id"]
        self.first = self.store.register_service(
            project_id=self.project_id, name="db", command="python3", arguments=["db.py"],
            working_directory="", port=9401, health_path="/health", expected_status=200,
            owner_id="voiceos-local",
        )
        self.second = self.store.register_service(
            project_id=self.project_id, name="api", command="python3", arguments=["api.py"],
            working_directory="", port=9402, health_path="/health", expected_status=200,
            owner_id="voiceos-local", depends_on=[self.first["service_id"]],
        )

    def tearDown(self) -> None:
        self.store.db.close()

    def test_services_belong_to_their_project(self) -> None:
        summary = population(self.store, now=1.0, device_id="laptop-1")
        self.assertEqual(summary["services"], 2)
        edges = self.store.resource_edges()
        belongs = [edge for edge in edges if edge["kind"] == RelationKind.BELONGS_TO.value]
        self.assertEqual(len(belongs), 2)
        self.assertTrue(all(edge["provenance"] == Provenance.CONFIGURED.value for edge in belongs))

    def test_services_run_on_the_local_device(self) -> None:
        population(self.store, now=1.0, device_id="laptop-1")
        runs_on = [edge for edge in self.store.resource_edges()
                   if edge["kind"] == RelationKind.RUNS_ON.value]
        self.assertEqual(len(runs_on), 2)
        self.assertTrue(all(edge["target"]["identity"] == "laptop-1" for edge in runs_on))

    def test_a_declared_dependency_becomes_an_edge(self) -> None:
        population(self.store, now=1.0, device_id="laptop-1")
        depends = [edge for edge in self.store.resource_edges()
                   if edge["kind"] == RelationKind.DEPENDS_ON.value]
        self.assertEqual(len(depends), 1)
        self.assertEqual(depends[0]["source"]["identity"], self.second["service_id"])
        self.assertEqual(depends[0]["target"]["identity"], self.first["service_id"])
        # Declared by its owner, which is stronger than inferred and weaker than observed.
        self.assertEqual(depends[0]["provenance"], Provenance.USER_DECLARED.value)

    def test_population_is_idempotent(self) -> None:
        population(self.store, now=1.0, device_id="laptop-1")
        first = len(self.store.resource_edges())
        population(self.store, now=2.0, device_id="laptop-1")
        self.assertEqual(len(self.store.resource_edges()), first,
                         "re-observing the same relationship must not grow the table")

    def test_a_service_that_names_itself_is_not_a_dependency(self) -> None:
        edges = edges_for_services(
            [{"service_id": "a", "project_id": "p", "name": "a", "depends_on": ["a"]}],
            [{"project_id": "p", "name": "p"}], now=1.0,
        )
        self.assertEqual([edge for edge in edges if edge.kind is RelationKind.DEPENDS_ON], [])

    def test_an_unregistered_dependency_is_not_asserted(self) -> None:
        edges = edges_for_services(
            [{"service_id": "a", "project_id": "p", "name": "a", "depends_on": ["ghost"]}],
            [{"project_id": "p", "name": "p"}], now=1.0,
        )
        self.assertEqual([edge for edge in edges if edge.kind is RelationKind.DEPENDS_ON], [])


class TestOnlyAnObservedDependencyBlocks(unittest.TestCase):
    def setUp(self) -> None:
        self.dir = tempfile.mkdtemp(prefix="blocking-")
        self.store = ProjectGoalStore(str(Path(self.dir, "p.db")))
        self.project = self.store.register_project(
            name="demo", root="proj", kind="folder", kinds=[], scripts=[],
            owner_id="voiceos-local",
        )
        self.project_id = self.project["project_id"]
        self.dependency = self.store.register_service(
            project_id=self.project_id, name="db", command="python3", arguments=["db.py"],
            working_directory="", port=9401, health_path="/health", expected_status=200,
            owner_id="voiceos-local",
        )
        self.service = self.store.register_service(
            project_id=self.project_id, name="api", command="python3", arguments=["api.py"],
            working_directory="", port=9402, health_path="/health", expected_status=200,
            owner_id="voiceos-local", depends_on=[self.dependency["service_id"]],
        )

    def tearDown(self) -> None:
        self.store.db.close()

    def _blocked(self, states: dict[str, str]) -> dict | None:
        return blocking_dependency(self.store, service=self.service, observed_states=states)

    def test_a_stopped_dependency_blocks(self) -> None:
        blocked = self._blocked({self.dependency["service_id"]: "stopped"})
        assert blocked is not None
        self.assertEqual(blocked["name"], "db")

    def test_a_running_dependency_does_not_block(self) -> None:
        self.assertIsNone(self._blocked({self.dependency["service_id"]: "running"}))

    def test_an_unobserved_dependency_does_not_block(self) -> None:
        # "Could not check" is not "broken".
        self.assertIsNone(self._blocked({}))

    def test_an_unknown_state_does_not_block(self) -> None:
        self.assertIsNone(self._blocked({self.dependency["service_id"]: "unknown"}))

    def test_a_service_without_declared_dependencies_is_never_blocked(self) -> None:
        self.assertIsNone(
            blocking_dependency(self.store, service=self.dependency,
                                observed_states={self.service["service_id"]: "stopped"})
        )

    def test_the_status_payload_maps_names_to_states(self) -> None:
        states = observed_service_states({"servers": [
            {"label": "db", "process_state": "stopped"},
            {"label": "api", "state": "running"},
            {"label": "junk"},
        ]})
        self.assertEqual(states, {"db": "stopped", "api": "running"})

    def test_names_are_rekeyed_to_ids(self) -> None:
        from actionmesh.voiceos.resourcegraph import states_by_service_id

        states = states_by_service_id(
            {"db": "stopped", "api": "running"},
            [{"service_id": "s1", "name": "db"}, {"service_id": "s2", "name": "api"}],
        )
        self.assertEqual(states, {"s1": "stopped", "s2": "running"})

    def test_an_ambiguous_name_is_dropped_not_guessed(self) -> None:
        from actionmesh.voiceos.resourcegraph import states_by_service_id

        states = states_by_service_id(
            {"db": "stopped"},
            [{"service_id": "s1", "name": "db"}, {"service_id": "s2", "name": "db"}],
        )
        self.assertEqual(states, {}, "a row that could be either service is evidence for neither")


class TestTheRecoveryRefusesADownDependency(unittest.TestCase):
    def setUp(self) -> None:
        self.dir = tempfile.mkdtemp(prefix="dep-recovery-")
        self.store = MissionStore(str(Path(self.dir, "m.db")))
        self.mission = Mission(
            mission_id="m1", objective="keep api up", state=Lifecycle.ACTIVE,
            recovery=RecoveryPolicy.PREAUTHORIZED_BOUNDED_REPAIR, max_repairs=2,
            resources=("svc-api",), device_id="laptop-1",
            success_conditions=({"kind": "http_service"},),
        )
        self.store.save_mission(self.mission, next_observation_at=1.0)
        self.dispatches: list[str] = []

    def tearDown(self) -> None:
        self.store.close()

    def _runner(self, blocked: dict | None) -> RecoveryRunner:
        async def observer(mission):
            return ObservationResult(Verdict.VIOLATED, fault="service_unreachable")

        class Decision:
            allowed, reason = True, ""

        async def execute(mission, proposal):
            self.dispatches.append(proposal.action_type)
            return type("R", (), {"execution_id": "e"})()

        return RecoveryRunner(
            store=self.store, observer=observer, execute=execute,
            authorize=lambda m, p: Decision(), clock=lambda: 1000.0,
            dependency_check=lambda mission: blocked,
        )

    def proposal(self) -> Proposal:
        return Proposal(
            proposal_id="p1", mission_id="m1", action_type="device.server.start",
            parameters={"name": "api"}, resource="svc-api", device_id="laptop-1",
        )

    def test_a_blocked_repair_is_not_dispatched(self) -> None:
        runner = self._runner({"service_id": "db", "name": "db"})
        attempt = asyncio.run(runner.attempt(self.mission, self.proposal()))
        self.assertIs(attempt.state, RecoveryState.ESCALATED)
        self.assertIn("dependency", attempt.detail)
        self.assertEqual(self.dispatches, [], "a repair that cannot help is not dispatched")
        loaded = self.store.get_mission("m1")
        assert loaded is not None
        self.assertEqual(loaded[0].repairs, 0, "and no attempt is spent on it")

    def test_an_unblocked_repair_proceeds(self) -> None:
        runner = self._runner(None)
        attempt = asyncio.run(runner.attempt(self.mission, self.proposal()))
        self.assertIs(attempt.state, RecoveryState.FAILED)
        self.assertEqual(self.dispatches, ["device.server.start"])

    def test_a_check_that_raises_does_not_block(self) -> None:
        async def observer(mission):
            return ObservationResult(Verdict.VIOLATED)

        class Decision:
            allowed, reason = True, ""

        async def execute(mission, proposal):
            self.dispatches.append(proposal.action_type)
            return type("R", (), {"execution_id": "e"})()

        def broken_check(mission):
            raise RuntimeError("store unavailable")

        runner = RecoveryRunner(
            store=self.store, observer=observer, execute=execute,
            authorize=lambda m, p: Decision(), clock=lambda: 1000.0,
            dependency_check=broken_check,
        )
        attempt = asyncio.run(runner.attempt(self.mission, self.proposal()))
        self.assertNotEqual(attempt.state, RecoveryState.ESCALATED)
        self.assertEqual(self.dispatches, ["device.server.start"],
                         "an unreadable dependency is not evidence it is down")


class TestTheCycleRefreshesTheGraph(unittest.TestCase):
    def test_the_coordinator_populates_once_per_cycle(self) -> None:
        from actionmesh.voiceos.coordinator import Coordinator

        store = MissionStore(":memory:")
        calls: list[str] = []

        def populate():
            calls.append("populated")
            return {"edges": 3}

        coordinator = Coordinator(
            store, observer=lambda mission: ObservationResult(Verdict.MET),
            holder="w", clock=lambda: 1000.0,
        )
        coordinator.populate_graph = populate
        coordinator.cycle()
        self.assertEqual(calls, ["populated"])
        self.assertEqual(coordinator.last_population, {"edges": 3})
        store.close()

    def test_a_failing_population_does_not_stop_the_cycle(self) -> None:
        from actionmesh.voiceos.coordinator import Coordinator

        store = MissionStore(":memory:")
        store.save_mission(
            Mission(mission_id="m1", objective="x", state=Lifecycle.ACTIVE,
                    success_conditions=({"kind": "file_exists"},), resources=("a.txt",)),
            next_observation_at=0.0,
        )
        observed: list[str] = []

        def populate():
            raise RuntimeError("no graph today")

        coordinator = Coordinator(
            store, observer=lambda mission: ObservationResult(Verdict.MET) if not observed.append("x") else None,
            holder="w", clock=lambda: 1000.0,
        )
        coordinator.populate_graph = populate
        result = coordinator.cycle()
        self.assertTrue(result.observed, "the mission was still observed")
        self.assertIn("error", coordinator.last_population)
        store.close()


if __name__ == "__main__":
    unittest.main()