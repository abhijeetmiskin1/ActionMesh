"""The durable effect journal: written before the effect, read after a restart.

The point of these tests is the *restart* case. Within one run the provider knows what it
wrote and can precondition an undo on it; after a process dies that knowledge is gone, and
an undo that guesses is how a rollback destroys data. Everything here goes through the
store, so nothing survives by being in memory.
"""

from __future__ import annotations

import tempfile
import unittest
from pathlib import Path

from actionmesh.voiceos.effect_journal import (
    capture_digests,
    compensation_eligibility,
    reconcile,
    record_applied,
    record_prepared,
)
from actionmesh.voiceos.mission_store import MissionStore


class _Preview:
    def __init__(self, scope: str = "proj") -> None:
        self.preview_id = "preview_1"
        self.scope = scope
        self.device_id = "laptop-1"
        self.project_id = "p1"
        self.before = {f"{scope}/release.txt": {"content": b"candidate build\n"}}
        self.operations = [{"op": "edit", "path": "release.txt",
                            "find": "candidate", "replace": "ready"}]


def _planned(scope: str = "proj") -> list[dict]:
    return [{"index": 0, "path": f"{scope}/release.txt",
             "apply": "device.files.edit", "reversible": True}]


class _Case(unittest.TestCase):
    def setUp(self) -> None:
        self.dir = tempfile.mkdtemp(prefix="journal-")
        self.store = MissionStore(str(Path(self.dir, "m.db")))
        self.preview = _Preview()

    def tearDown(self) -> None:
        self.store.close()

    def prepared(self) -> list[str]:
        return record_prepared(
            self.store, self.preview, _planned(),
            actor_id="u1", device_id="laptop-1", project_id="p1", now=1000.0,
        )

    def reopen(self) -> None:
        """Simulate a restart: the store object is new, nothing is in memory."""
        path = self.store.path
        self.store.close()
        self.store = MissionStore(path)


class TestIntentIsDurableBeforeTheEffect(_Case):
    def test_preparing_records_the_operation_and_captures_the_original(self) -> None:
        written = self.prepared()
        self.assertEqual(written, ["op_0"])
        rows = self.store.operations_for("preview_1")
        self.assertEqual(len(rows), 1)
        self.assertEqual(rows[0]["state"], "dispatching",
                         "an operation about to run is in flight, not applied")
        capture = self.store.get_capture("preview_1", "proj/release.txt")
        assert capture is not None
        self.assertEqual(capture["content"], "candidate build\n")

    def test_the_original_content_survives_a_restart(self) -> None:
        self.prepared()
        self.reopen()
        capture = self.store.get_capture("preview_1", "proj/release.txt")
        assert capture is not None
        self.assertEqual(capture["content"], "candidate build\n",
                         "the content an undo needs is not lost with the process")

    def test_the_digest_of_the_captured_content_is_recorded(self) -> None:
        digests = capture_digests(self.preview)
        self.assertIn("proj/release.txt", digests)
        self.assertEqual(len(digests["proj/release.txt"]), 64)


class TestCompensationIsRefusedWhenTheEffectIsUnknown(_Case):
    def test_an_unobserved_operation_is_treated_as_uncertain(self) -> None:
        self.prepared()
        record_applied(self.store, "preview_1", outcomes={"op_0": {"state": "failed"}},
                       now=1001.0)
        rows = self.store.operations_for("preview_1")
        self.assertEqual(rows[0]["state"], "failed")

    def test_a_success_without_an_observed_digest_is_uncertain_not_applied(self) -> None:
        # The execution said success but nothing observed the result. The effect may have
        # landed; the record must not claim to know what it wrote.
        self.prepared()
        record_applied(self.store, "preview_1", outcomes={"op_0": {"state": "success"}},
                       now=1001.0)
        rows = self.store.operations_for("preview_1")
        self.assertEqual(rows[0]["state"], "uncertain")

    def test_an_uncertain_operation_cannot_be_compensated(self) -> None:
        self.prepared()
        record_applied(self.store, "preview_1", outcomes={"op_0": {"state": "success"}},
                       now=1001.0)
        verdict = compensation_eligibility(
            self.store, manifest_id="preview_1", path="proj/release.txt",
            current_digest="whatever", now=1002.0,
        )
        self.assertFalse(verdict["eligible"])
        self.assertIn("never observed", verdict["reason"])

    def test_an_observed_operation_is_eligible_only_when_the_file_still_matches(self) -> None:
        self.prepared()
        record_applied(self.store, "preview_1",
                       outcomes={"op_0": {"state": "success", "sha256": "d" * 64}},
                       now=1001.0)
        ok = compensation_eligibility(
            self.store, manifest_id="preview_1", path="proj/release.txt",
            current_digest="d" * 64, now=1002.0,
        )
        self.assertTrue(ok["eligible"], ok["reason"])
        self.assertEqual(ok["restore"], "candidate build\n")

    def test_a_newer_change_makes_compensation_a_conflict(self) -> None:
        self.prepared()
        record_applied(self.store, "preview_1",
                       outcomes={"op_0": {"state": "success", "sha256": "d" * 64}},
                       now=1001.0)
        verdict = compensation_eligibility(
            self.store, manifest_id="preview_1", path="proj/release.txt",
            current_digest="someone-elses" * 4, now=1002.0,
        )
        self.assertFalse(verdict["eligible"])
        self.assertTrue(verdict.get("conflict"))
        self.assertIn("changed since", verdict["reason"])

    def test_revoked_authority_refuses_compensation(self) -> None:
        self.prepared()
        record_applied(self.store, "preview_1",
                       outcomes={"op_0": {"state": "success", "sha256": "d" * 64}},
                       now=1001.0)
        verdict = compensation_eligibility(
            self.store, manifest_id="preview_1", path="proj/release.txt",
            current_digest="d" * 64, authority=False, now=1002.0,
        )
        self.assertFalse(verdict["eligible"])
        self.assertIn("no longer", verdict["reason"])

    def test_compensation_eligibility_survives_a_restart(self) -> None:
        self.prepared()
        record_applied(self.store, "preview_1",
                       outcomes={"op_0": {"state": "success", "sha256": "d" * 64}},
                       now=1001.0)
        self.reopen()
        verdict = compensation_eligibility(
            self.store, manifest_id="preview_1", path="proj/release.txt",
            current_digest="d" * 64, now=1002.0,
        )
        self.assertTrue(verdict["eligible"], verdict["reason"])
        self.assertEqual(verdict["restore"], "candidate build\n")


class TestReconciliationReportsWithoutReplaying(_Case):
    def test_an_in_flight_operation_is_reported_for_observation(self) -> None:
        self.prepared()
        self.reopen()
        summary = reconcile(self.store, now=1005.0)
        self.assertEqual(summary["examined"], 1)
        entry = summary["operations"][0]
        self.assertEqual(entry["path"], "proj/release.txt")
        self.assertIn("re-observe", entry["next"])
        # Nothing was settled by the reconciler: it reports, it does not dispatch.
        rows = self.store.operations_for("preview_1")
        self.assertEqual(rows[0]["state"], "dispatching")

    def test_a_settled_operation_is_not_reported(self) -> None:
        self.prepared()
        record_applied(self.store, "preview_1",
                       outcomes={"op_0": {"state": "success", "sha256": "d" * 64}},
                       now=1001.0)
        self.reopen()
        summary = reconcile(self.store, now=1005.0)
        self.assertEqual(summary["examined"], 0)


if __name__ == "__main__":
    unittest.main()
