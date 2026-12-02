"""DS-01..DS-07 — durable missions, atomic claim, restart across processes.

The point of this store is that a restart does not forget. An in-process round trip
proves serialisation; only a second *process* proves durability, so that is what the
restart test does.
"""

from __future__ import annotations

import json
import subprocess
import sys
import tempfile
import textwrap
import unittest
from pathlib import Path

from actionmesh.core.resourcegraph import Kind, Provenance, Ref, Relation, RelationKind
from actionmesh.voiceos.continuum_mission import Lifecycle, Mission, Verdict
from actionmesh.voiceos.mission_store import MissionStore


def _mission(**kwargs) -> Mission:
    options = {"mission_id": "m1", "objective": "keep the API up", "actor_id": "u1",
               "state": Lifecycle.ACTIVE}
    options.update(kwargs)
    return Mission(**options)


class TestMissionPersistence(unittest.TestCase):
    def setUp(self) -> None:
        self.dir = tempfile.mkdtemp(prefix="mission-store-")
        self.path = str(Path(self.dir, "missions.db"))
        self.store = MissionStore(self.path)

    def tearDown(self) -> None:
        self.store.close()

    def test_a_mission_round_trips_with_its_verdict_and_budget(self) -> None:
        mission = _mission(state=Lifecycle.OBSERVING, verdict=Verdict.VIOLATED,
                           verdict_at=42.0, repairs=1, max_repairs=3,
                           resources=("service:api",), evidence=("exec:7",))
        self.store.save_mission(mission, next_observation_at=100.0)
        loaded = self.store.get_mission("m1")
        assert loaded is not None
        restored, due = loaded
        self.assertIs(restored.state, Lifecycle.OBSERVING)
        self.assertIs(restored.verdict, Verdict.VIOLATED)
        self.assertEqual(restored.repairs, 1)
        self.assertEqual(due, 100.0)

    def test_a_second_store_on_the_same_file_sees_the_mission(self) -> None:
        self.store.save_mission(_mission())
        other = MissionStore(self.path)
        try:
            self.assertIsNotNone(other.get_mission("m1"))
        finally:
            other.close()

    def test_due_selection_excludes_paused_and_future_missions(self) -> None:
        self.store.save_mission(_mission(mission_id="due"), next_observation_at=50.0)
        self.store.save_mission(_mission(mission_id="future"), next_observation_at=500.0)
        self.store.save_mission(_mission(mission_id="paused", state=Lifecycle.PAUSED),
                                next_observation_at=50.0)
        due = self.store.due_missions(now=100.0)
        self.assertEqual([m.mission_id for m, _ in due], ["due"])

    def test_an_unknown_state_in_stored_data_does_not_crash_the_load(self) -> None:
        self.store.save_mission(_mission())
        self.store.connection.execute(
            "UPDATE missions SET payload = ? WHERE mission_id = 'm1'",
            (json.dumps({"mission_id": "m1", "objective": "o", "state": "vibing"}),),
        )
        self.store.connection.commit()
        loaded = self.store.get_mission("m1")
        assert loaded is not None
        self.assertIs(loaded[0].state, Lifecycle.DRAFT)


class TestClaimIsTransactional(unittest.TestCase):
    def setUp(self) -> None:
        self.dir = tempfile.mkdtemp(prefix="mission-claim-")
        self.path = str(Path(self.dir, "missions.db"))
        self.store = MissionStore(self.path)
        self.store.save_mission(_mission())

    def tearDown(self) -> None:
        self.store.close()

    def test_only_one_holder_at_a_time(self) -> None:
        self.assertEqual(self.store.claim("m1", "worker-a", now=0.0, lease_s=10.0), 1)
        self.assertIsNone(self.store.claim("m1", "worker-b", now=1.0, lease_s=10.0))

    def test_an_expired_lease_can_be_taken_over_with_a_new_epoch(self) -> None:
        first = self.store.claim("m1", "worker-a", now=0.0, lease_s=10.0)
        second = self.store.claim("m1", "worker-b", now=100.0, lease_s=10.0)
        self.assertEqual(first, 1)
        self.assertEqual(second, 2)

    def test_after_takeover_the_old_epoch_cannot_write(self) -> None:
        self.store.claim("m1", "worker-a", now=0.0, lease_s=10.0)
        self.store.claim("m1", "worker-b", now=100.0, lease_s=10.0)
        self.assertFalse(self.store.holds("m1", "worker-a", 1, now=100.0))
        self.assertTrue(self.store.holds("m1", "worker-b", 2, now=100.0))

    def test_an_abandoned_lease_is_reported(self) -> None:
        self.store.claim("m1", "worker-a", now=0.0, lease_s=10.0)
        self.assertEqual(self.store.abandoned(now=5.0), [])
        self.assertEqual(self.store.abandoned(now=11.0), ["m1"])


class TestRepairBudgetIsAtomic(unittest.TestCase):
    def setUp(self) -> None:
        self.dir = tempfile.mkdtemp(prefix="mission-budget-")
        self.path = str(Path(self.dir, "missions.db"))
        self.store = MissionStore(self.path)

    def tearDown(self) -> None:
        self.store.close()

    def test_the_budget_is_spent_once_per_reservation(self) -> None:
        from actionmesh.voiceos.continuum_mission import RecoveryPolicy

        self.store.save_mission(_mission(max_repairs=2,
                                         recovery=RecoveryPolicy.APPROVAL_REQUIRED))
        self.assertTrue(self.store.reserve_repair("m1", now=0.0))
        self.assertTrue(self.store.reserve_repair("m1", now=0.0))
        self.assertFalse(self.store.reserve_repair("m1", now=0.0), "the third is refused")
        loaded = self.store.get_mission("m1")
        assert loaded is not None
        self.assertEqual(loaded[0].repairs, 2)

    def test_a_mission_that_may_not_repair_is_refused(self) -> None:
        self.store.save_mission(_mission(max_repairs=5))
        self.assertFalse(self.store.reserve_repair("m1", now=0.0))


class TestEdgesAndCaptures(unittest.TestCase):
    def setUp(self) -> None:
        self.dir = tempfile.mkdtemp(prefix="mission-edges-")
        self.store = MissionStore(str(Path(self.dir, "missions.db")))

    def tearDown(self) -> None:
        self.store.close()

    def test_an_edge_round_trips_and_stale_edges_can_be_excluded(self) -> None:
        api = Ref(Kind.SERVICE, "api", scope="proj-a")
        db = Ref(Kind.SERVICE, "db", scope="proj-a")
        edge = Relation(edge_id="e1", source=api, target=db,
                        kind=RelationKind.DEPENDS_ON, provenance=Provenance.CONFIGURED)
        self.store.save_edge(edge)
        self.assertEqual(len(self.store.edges_from(api.key())), 1)
        self.store.save_edge(Relation(edge_id="e1", source=api, target=db,
                                      kind=RelationKind.DEPENDS_ON,
                                      provenance=Provenance.CONFIGURED, stale=True))
        self.assertEqual(self.store.edges_from(api.key()), [])
        self.assertEqual(len(self.store.edges_from(api.key(), include_stale=True)), 1)

    def test_captured_content_is_stored_apart_and_expires(self) -> None:
        self.store.save_capture("mfd", "notes.md", content="original", digest="abc",
                                now=0.0, retention_s=10.0)
        found = self.store.get_capture("mfd", "notes.md")
        assert found is not None
        self.assertEqual(found["content"], "original")
        self.assertEqual(self.store.purge_expired_captures(now=5.0), 0)
        self.assertEqual(self.store.purge_expired_captures(now=11.0), 1)
        self.assertIsNone(self.store.get_capture("mfd", "notes.md"))

    def test_a_mission_listing_never_returns_captured_content(self) -> None:
        # Captures live in their own table, so a listing endpoint cannot leak a file.
        self.store.save_mission(_mission())
        self.store.save_capture("mfd", "notes.md", content="secret text",
                                digest="abc", now=0.0)
        listing = json.dumps([m.as_dict() for m in self.store.list_missions()])
        self.assertNotIn("secret text", listing)


class TestRestartAcrossProcesses(unittest.TestCase):
    """DS-07: a second *process* reloads the mission, its edges and its journal."""

    def test_a_fresh_process_sees_the_same_mission(self) -> None:
        directory = tempfile.mkdtemp(prefix="mission-restart-")
        path = str(Path(directory, "missions.db"))
        store = MissionStore(path)
        store.save_mission(_mission(state=Lifecycle.OBSERVING,
                                    verdict=Verdict.MET, repairs=1, max_repairs=3),
                           next_observation_at=123.0)
        api = Ref(Kind.SERVICE, "api")
        store.save_edge(Relation(edge_id="e1", source=api, target=Ref(Kind.DEVICE, "laptop-1"),
                                 kind=RelationKind.RUNS_ON, provenance=Provenance.OBSERVED))
        store.close()

        script = textwrap.dedent(f"""
            import json
            from actionmesh.voiceos.mission_store import MissionStore
            store = MissionStore({path!r})
            mission, due = store.get_mission("m1")
            print(json.dumps({{
                "state": mission.state.value,
                "verdict": mission.verdict.value,
                "repairs": mission.repairs,
                "due": due,
                "edges": len(store.load_edges()),
            }}))
            store.close()
        """)
        result = subprocess.run([sys.executable, "-c", script], capture_output=True,
                                text=True, cwd=str(Path(__file__).resolve().parents[2]))
        self.assertEqual(result.returncode, 0, result.stderr)
        payload = json.loads(result.stdout.strip())
        self.assertEqual(payload["state"], "observing")
        self.assertEqual(payload["verdict"], "met")
        self.assertEqual(payload["repairs"], 1)
        self.assertEqual(payload["due"], 123.0)
        self.assertEqual(payload["edges"], 1)


    def test_a_mission_survives_a_process_that_dies_without_closing(self) -> None:
        """The real durability question: is the write committed, or only in a buffer?

        A clean close would flush anything, so a mutation test that removed the commit
        still passed. This kills the writer mid-process and reads from a second one,
        which is what a crash actually looks like.
        """
        directory = tempfile.mkdtemp(prefix="mission-crash-")
        path = str(Path(directory, "missions.db"))
        writer = textwrap.dedent(f"""
            from actionmesh.voiceos.continuum_mission import Lifecycle, Mission
            from actionmesh.voiceos.mission_store import MissionStore
            store = MissionStore({path!r})
            store.save_mission(Mission(mission_id="crash", objective="survive",
                                       state=Lifecycle.ACTIVE), next_observation_at=9.0)
            # No close(), no explicit commit beyond the store's own: exit abruptly,
            # the way a killed backend does.
            import os
            os._exit(0)
        """)
        first = subprocess.run([sys.executable, "-c", writer], capture_output=True, text=True,
                               cwd=str(Path(__file__).resolve().parents[2]))
        self.assertEqual(first.returncode, 0, first.stderr)

        reader = textwrap.dedent(f"""
            import json
            from actionmesh.voiceos.mission_store import MissionStore
            store = MissionStore({path!r})
            found = store.get_mission("crash")
            print(json.dumps({{"found": found is not None,
                               "due": found[1] if found else None}}))
        """)
        second = subprocess.run([sys.executable, "-c", reader], capture_output=True, text=True,
                                cwd=str(Path(__file__).resolve().parents[2]))
        self.assertEqual(second.returncode, 0, second.stderr)
        payload = json.loads(second.stdout.strip())
        self.assertTrue(payload["found"], "the write must be committed before the process dies")
        self.assertEqual(payload["due"], 9.0)


if __name__ == "__main__":
    unittest.main()


class TestARefusedDecisionStaysClosed(unittest.TestCase):
    """Found by review: refusing a resume un-claimed the approval *and* dropped the
    parked run.

    The two halves disagreed — the approval was put back to `pending` while the
    execution it named was gone, so the action advertised an approval that could no
    longer happen. A decision that was attempted and refused is now recorded as
    refused, and no later approval of the same action can claim it again.
    """

    def setUp(self) -> None:
        self.dir = tempfile.mkdtemp(prefix="refused-")
        self.store = MissionStore(str(Path(self.dir, "m.db")))

    def tearDown(self) -> None:
        self.store.close()

    def test_a_refused_decision_cannot_be_claimed_again(self) -> None:
        self.store.link_action("act_1", "m1", "digest", now=1.0)
        self.assertTrue(self.store.claim_action_decision(
            "act_1", decision="approved", now=2.0)[0])
        self.store.refuse_action_decision("act_1", now=3.0)
        allowed, why = self.store.claim_action_decision(
            "act_1", decision="approved", now=4.0)
        self.assertFalse(allowed, why)
        binding = self.store.action_binding("act_1")
        assert binding is not None
        self.assertEqual(binding["state"], "refused")
        # The binding must name the action it is a binding *of*: a receipt binds
        # approval_id/approval_action_id from this row, so an omitted id produced
        # receipts that named no approval even when one had happened. Found in a
        # live packaged acceptance; the receipt unit test passed only because its
        # synthetic approval included the key.
        self.assertEqual(binding["action_id"], "act_1")

    def test_a_refused_action_is_no_longer_pending_and_offers_nothing(self) -> None:
        self.store.link_action("act_1", "m1", "digest", now=1.0)
        self.store.claim_action_decision("act_1", decision="approved", now=2.0)
        self.store.refuse_action_decision("act_1", now=3.0)
        self.assertEqual(self.store.pending_actions_for("m1"), [],
                         "a refused action must not keep advertising itself")
