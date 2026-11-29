"""ResourceGraph C-03/C-04 — provenance is part of the edge; scope gates the walk.

The two failures that matter: an inferred dependency being treated as an observed one,
and an unauthorised node leaking through the *shape* of a traversal result.
"""

from __future__ import annotations

import unittest

from actionmesh.core.resourcegraph import (
    Graph,
    Kind,
    Provenance,
    Ref,
    Relation,
    RelationKind,
    process_ref,
)


def _edge(n: int, source: Ref, target: Ref, kind=RelationKind.DEPENDS_ON,
          provenance=Provenance.OBSERVED) -> Relation:
    return Relation(edge_id=f"e{n}", source=source, target=target, kind=kind,
                    provenance=provenance)


class TestIdentityIsMoreThanAName(unittest.TestCase):
    def test_a_process_reference_needs_a_verified_instance(self) -> None:
        # A pid is reused by the OS; without the instance identity the reference names
        # a number, not a process.
        with self.assertRaises(ValueError):
            process_ref("laptop-1", 4242, "")

    def test_a_process_reference_carries_device_pid_and_instance(self) -> None:
        ref = process_ref("laptop-1", 4242, "inst-abc")
        self.assertEqual(ref.identity_extra["device_id"], "laptop-1")
        self.assertEqual(ref.identity_extra["pid"], "4242")
        self.assertEqual(ref.identity_extra["instance"], "inst-abc")

    def test_two_processes_with_the_same_pid_are_different_resources(self) -> None:
        first = process_ref("laptop-1", 4242, "inst-a")
        second = process_ref("laptop-1", 4242, "inst-b")
        self.assertNotEqual(first.key(), second.key())


class TestProvenanceCarriesWeight(unittest.TestCase):
    def test_only_established_provenance_counts_as_evidence(self) -> None:
        self.assertTrue(Provenance.CONFIGURED.is_evidence)
        self.assertTrue(Provenance.OBSERVED.is_evidence)
        self.assertFalse(Provenance.INFERRED.is_evidence)
        self.assertFalse(Provenance.UNKNOWN.is_evidence)

    def test_an_inferred_edge_can_be_excluded_from_a_traversal(self) -> None:
        graph = Graph()
        api = Ref(Kind.SERVICE, "api")
        db = Ref(Kind.SERVICE, "db")
        graph.add(_edge(1, api, db, provenance=Provenance.INFERRED))
        self.assertTrue(graph.walk(api).reached, "a suggestion may follow an inferred edge")
        self.assertFalse(
            graph.walk(api, include_inferred=False).reached,
            "a decision about what to change must not",
        )


class TestTraversalRespectsScope(unittest.TestCase):
    def test_an_unauthorised_node_is_never_entered_or_named(self) -> None:
        graph = Graph()
        api = Ref(Kind.SERVICE, "api", scope="proj-a")
        secret = Ref(Kind.FILE, "secrets.env", scope="proj-b", label="secrets.env")
        behind = Ref(Kind.SERVICE, "admin", scope="proj-b")
        graph.add(_edge(1, api, secret))
        graph.add(_edge(2, secret, behind))

        seen = []
        result = graph.walk(api, visible=lambda ref: seen.append(ref.label) or ref.scope != "proj-b")
        self.assertEqual(result.reached, ())
        self.assertEqual(result.skipped, 1, "the refusal is counted")
        # The refused node's own edge was never followed, and its name is not in the result.
        self.assertNotIn("secrets.env", str(result.as_dict()))
        self.assertNotIn("admin", str(result.as_dict()))

    def test_a_stale_edge_is_not_followed(self) -> None:
        graph = Graph()
        api = Ref(Kind.SERVICE, "api")
        db = Ref(Kind.SERVICE, "db")
        graph.add(_edge(1, api, db))
        graph.mark_stale(lambda edge: True)
        self.assertEqual(graph.walk(api).reached, ())

    def test_a_cycle_terminates(self) -> None:
        graph = Graph()
        a = Ref(Kind.SERVICE, "a")
        b = Ref(Kind.SERVICE, "b")
        graph.add(_edge(1, a, b))
        graph.add(_edge(2, b, a))
        result = graph.walk(a)
        self.assertEqual([r.identity for r in result.reached], ["b"])
        self.assertFalse(result.truncated, "a cycle is not a truncation")

    def test_depth_and_node_limits_are_reported(self) -> None:
        graph = Graph()
        nodes = [Ref(Kind.PROCESS, f"p{i}") for i in range(6)]
        for index in range(5):
            graph.add(_edge(index, nodes[index], nodes[index + 1]))
        shallow = graph.walk(nodes[0], max_depth=2)
        self.assertEqual(len(shallow.reached), 2)
        self.assertTrue(shallow.truncated, "it stopped at a limit, not at the end")
        capped = graph.walk(nodes[0], max_nodes=1)
        self.assertEqual(len(capped.reached), 1)
        self.assertTrue(capped.truncated)


class TestRelationshipKindsAreBounded(unittest.TestCase):
    def test_only_the_declared_kinds_exist(self) -> None:
        self.assertEqual(
            {k.value for k in RelationKind},
            {"belongs_to", "runs_on", "contains", "depends_on", "uses_configuration",
             "observes", "modifies", "verifies", "authorizes", "produced_by",
             "affects", "conflicts_with", "recovered_by", "replaces", "associated_with"},
        )

    def test_a_traversal_can_restrict_to_one_relationship(self) -> None:
        graph = Graph()
        api = Ref(Kind.SERVICE, "api")
        db = Ref(Kind.SERVICE, "db")
        host = Ref(Kind.DEVICE, "laptop-1")
        graph.add(_edge(1, api, db, kind=RelationKind.DEPENDS_ON))
        graph.add(_edge(2, api, host, kind=RelationKind.RUNS_ON))
        only_host = graph.walk(api, kinds=(RelationKind.RUNS_ON,))
        self.assertEqual([r.kind for r in only_host.reached], [Kind.DEVICE])


class TestSerialization(unittest.TestCase):
    def test_a_ref_round_trips_and_refuses_a_non_object(self) -> None:
        ref = Ref(Kind.FILE, "notes.md", scope="proj-a", label="notes")
        restored = Ref.from_dict(ref.as_dict())
        assert restored is not None
        self.assertEqual(restored.key(), ref.key())
        self.assertIsNone(Ref.from_dict({"kind": "nonsense", "identity": "x"}))
        self.assertIsNone(Ref.from_dict({"kind": "file", "identity": ""}))


class TestAStaleRowDoesNotOverrideTheLiveOne(unittest.TestCase):
    """A restart leaves the previous row behind; the running one is the resource.

    Found while building dependency-aware recovery. `device.server.status` returns the
    old stopped process *and* the new running one under the same label. Taking the last
    row meant a dead row could report a live service as down — and the dependency gate
    would then refuse to repair a service whose dependency was actually fine.
    """

    def test_a_running_row_wins_regardless_of_order(self) -> None:
        from actionmesh.voiceos.resourcegraph import observed_service_states

        stopped_first = {"servers": [
            {"label": "api", "state": "stopped"}, {"label": "api", "state": "running"}]}
        running_first = {"servers": [
            {"label": "api", "state": "running"}, {"label": "api", "state": "stopped"}]}
        for payload in (stopped_first, running_first):
            with self.subTest(payload=payload):
                self.assertEqual(observed_service_states(payload)["api"], "running")

    def test_two_stopped_rows_both_read_stopped(self) -> None:
        from actionmesh.voiceos.resourcegraph import observed_service_states

        payload = {"servers": [
            {"label": "api", "state": "stopped"}, {"label": "api", "state": "exited"}]}
        self.assertEqual(observed_service_states(payload)["api"], "exited")

    def test_distinct_labels_are_unaffected(self) -> None:
        from actionmesh.voiceos.resourcegraph import observed_service_states

        payload = {"servers": [
            {"label": "api", "state": "running"}, {"label": "web", "state": "stopped"}]}
        states = observed_service_states(payload)
        self.assertEqual(states, {"api": "running", "web": "stopped"})


if __name__ == "__main__":
    unittest.main()
