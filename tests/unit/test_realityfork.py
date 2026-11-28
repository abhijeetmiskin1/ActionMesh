"""RealityFork RF-01/RF-05 — approval binds to content; undo cost is honest.

The two failures this guards: an approval that silently carries over to different
operations, and a deletion described as reversible. Both are the kind of claim that
looks fine until someone depends on it.
"""

from __future__ import annotations

import unittest

from actionmesh.agent.realityfork import (
    MANIFEST_VERSION,
    Reversibility,
    build,
    check_approval,
    digest_of,
    reversibility_of,
)

OPS = [
    {"op": "write", "path": "notes.md", "content": "new"},
    {"op": "create", "path": "log.txt", "content": "x"},
]


class TestApprovalBindsToContent(unittest.TestCase):
    def test_an_approval_for_this_manifest_passes(self) -> None:
        manifest = build(preview_id="p1", operations=OPS, captured=("notes.md",))
        self.assertTrue(check_approval(manifest, approval_digest=manifest.digest).ok)

    def test_a_different_manifest_does_not_inherit_the_approval(self) -> None:
        first = build(preview_id="p1", operations=OPS, captured=("notes.md",))
        changed = build(
            preview_id="p1",
            operations=[*OPS, {"op": "trash", "path": "important.txt"}],
            captured=("notes.md",),
        )
        verdict = check_approval(changed, approval_digest=first.digest)
        self.assertFalse(verdict.ok)
        self.assertIn("different content", verdict.reason)

    def test_operations_changing_after_the_manifest_makes_it_stale(self) -> None:
        manifest = build(preview_id="p1", operations=OPS, captured=("notes.md",))
        verdict = check_approval(
            manifest,
            approval_digest=manifest.digest,
            current_operations=[{"op": "trash", "path": "notes.md"}],
        )
        self.assertFalse(verdict.ok)
        self.assertIn("stale", verdict.reason)

    def test_an_empty_approval_is_not_a_wildcard(self) -> None:
        manifest = build(preview_id="p1", operations=OPS)
        verdict = check_approval(manifest, approval_digest="")
        self.assertFalse(verdict.ok)
        self.assertIn("no approval", verdict.reason)

    def test_argument_order_does_not_change_the_digest_but_operation_order_does(self) -> None:
        a = digest_of([{"op": "edit", "path": "x", "find": "a", "replace": "b"}])
        b = digest_of([{"replace": "b", "find": "a", "path": "x", "op": "edit"}])
        self.assertEqual(a, b, "key order is not material")
        c = digest_of([{"op": "edit", "path": "x", "find": "a", "replace": "b"},
                       {"op": "create", "path": "y"}])
        d = digest_of([{"op": "create", "path": "y"},
                       {"op": "edit", "path": "x", "find": "a", "replace": "b"}])
        self.assertNotEqual(c, d, "operation order is material")


class TestReversibilityIsHonest(unittest.TestCase):
    def test_trashing_a_file_is_partially_reversible(self) -> None:
        # ParallelWorld moves a file to the platform trash rather than unlinking it,
        # so the bytes survive — but ActionMesh cannot restore them without a supported
        # trash mechanism, so it is not a guaranteed undo.
        self.assertIs(
            reversibility_of({"op": "trash", "path": "x"}, original_captured=True),
            Reversibility.PARTIALLY_REVERSIBLE,
        )
        self.assertFalse(Reversibility.PARTIALLY_REVERSIBLE.may_be_undone)

    def test_an_edit_is_compensatable_only_when_the_original_was_captured(self) -> None:
        self.assertIs(
            reversibility_of({"op": "edit", "path": "x"}, original_captured=True),
            Reversibility.COMPENSATABLE,
        )
        self.assertIs(
            reversibility_of({"op": "edit", "path": "x"}, original_captured=False),
            Reversibility.IRREVERSIBLE,
        )

    def test_creating_a_new_file_is_reversible(self) -> None:
        self.assertIs(
            reversibility_of({"op": "create", "path": "new.txt"}, original_captured=False),
            Reversibility.REVERSIBLE,
        )

    def test_an_unknown_operation_is_unknown_not_reversible(self) -> None:
        self.assertIs(
            reversibility_of({"op": "transmute"}, original_captured=True),
            Reversibility.UNKNOWN,
        )

    def test_compensatable_is_not_the_same_as_undoable_for_free(self) -> None:
        self.assertTrue(Reversibility.REVERSIBLE.may_be_undone)
        self.assertTrue(Reversibility.COMPENSATABLE.may_be_undone)
        self.assertFalse(Reversibility.PARTIALLY_REVERSIBLE.may_be_undone)
        self.assertFalse(Reversibility.IRREVERSIBLE.may_be_undone)


class TestTheManifestSummary(unittest.TestCase):
    def test_the_worst_operation_decides_the_summary(self) -> None:
        manifest = build(
            preview_id="p1",
            operations=[{"op": "create", "path": "a"}, {"op": "trash", "path": "b"}],
        )
        self.assertIs(manifest.reversibility, Reversibility.IRREVERSIBLE)

    def test_unknown_outranks_compensatable(self) -> None:
        manifest = build(
            preview_id="p1",
            operations=[{"op": "edit", "path": "a"}, {"op": "mystery", "path": "b"}],
            captured=("a",),
        )
        self.assertIs(manifest.reversibility, Reversibility.UNKNOWN)

    def test_captured_is_what_makes_a_write_compensatable_in_the_summary(self) -> None:
        with_capture = build(preview_id="p", operations=[{"op": "edit", "path": "a"}],
                             captured=("a",))
        without = build(preview_id="p", operations=[{"op": "edit", "path": "a"}])
        self.assertIs(with_capture.reversibility, Reversibility.COMPENSATABLE)
        self.assertIs(without.reversibility, Reversibility.IRREVERSIBLE)

    def test_excluded_resources_are_named(self) -> None:
        manifest = build(preview_id="p", operations=[], excluded=(".env", "id_rsa"))
        self.assertEqual(manifest.excluded, (".env", "id_rsa"))

    def test_the_version_is_recorded(self) -> None:
        self.assertEqual(build(preview_id="p", operations=[]).version, MANIFEST_VERSION)


if __name__ == "__main__":
    unittest.main()


class TestFreshness(unittest.TestCase):
    def test_unchanged_operations_are_fresh(self) -> None:
        from actionmesh.agent.realityfork import check_freshness

        manifest = build(preview_id="p", operations=OPS)
        self.assertTrue(check_freshness(manifest, current_operations=OPS).ok)

    def test_changed_operations_are_rejected_with_both_digests(self) -> None:
        from actionmesh.agent.realityfork import check_freshness

        manifest = build(preview_id="p", operations=OPS)
        verdict = check_freshness(manifest, current_operations=[{"op": "trash", "path": "x"}])
        self.assertFalse(verdict.ok)
        self.assertIn("re-preview", verdict.reason)
        self.assertNotEqual(verdict.expected, verdict.found)

    def test_a_changed_project_or_device_is_rejected(self) -> None:
        from actionmesh.agent.realityfork import check_freshness

        manifest = build(preview_id="p", operations=OPS)
        self.assertFalse(
            check_freshness(manifest, current_operations=OPS, scope_matches=False).ok
        )
        self.assertFalse(
            check_freshness(manifest, current_operations=OPS, device_matches=False).ok
        )


class TestCompensationIsConditional(unittest.TestCase):
    def _entry(self, **kwargs):
        from actionmesh.agent.realityfork import JournalEntry

        options = {
            "manifest_id": "m", "operation": {"op": "edit", "path": "a"},
            "before": "original", "after": "written", "compensable": True,
            "state": "verified",
        }
        options.update(kwargs)
        return JournalEntry(**options)

    def test_compensation_proceeds_when_the_resource_still_matches(self) -> None:
        from actionmesh.agent.realityfork import check_compensation

        verdict = check_compensation(
            self._entry(), current_content="written", original_available=True
        )
        self.assertTrue(verdict.ok)

    def test_compensation_is_refused_when_something_else_changed_the_file(self) -> None:
        # The worker's later edit must not be destroyed by a rollback of our earlier one.
        from actionmesh.agent.realityfork import check_compensation

        verdict = check_compensation(
            self._entry(), current_content="someone else's edit", original_available=True
        )
        self.assertFalse(verdict.ok)
        self.assertIn("conflict", verdict.reason)

    def test_compensation_without_the_original_content_is_refused(self) -> None:
        from actionmesh.agent.realityfork import check_compensation

        verdict = check_compensation(
            self._entry(before=None), current_content="written", original_available=False
        )
        self.assertFalse(verdict.ok)
        self.assertIn("nothing to restore", verdict.reason)

    def test_an_irreversible_operation_is_not_compensated(self) -> None:
        from actionmesh.agent.realityfork import check_compensation

        verdict = check_compensation(
            self._entry(compensable=False), current_content="x", original_available=True
        )
        self.assertFalse(verdict.ok)


class TestRetrySafety(unittest.TestCase):
    def test_an_uncertain_operation_is_never_retried(self) -> None:
        from actionmesh.agent.realityfork import JournalEntry, may_retry

        for state in ("dispatching", "dispatched", "observing", "interrupted", "uncertain"):
            with self.subTest(state=state):
                entry = JournalEntry(manifest_id="m", operation={}, state=state)
                self.assertFalse(may_retry(entry), f"{state} may have applied already")

    def test_a_pending_or_failed_operation_may_be_retried(self) -> None:
        from actionmesh.agent.realityfork import JournalEntry, may_retry

        for state in ("pending", "authorized", "failed"):
            with self.subTest(state=state):
                entry = JournalEntry(manifest_id="m", operation={}, state=state)
                self.assertTrue(may_retry(entry))

    def test_an_unknown_state_is_refused_at_construction(self) -> None:
        from actionmesh.agent.realityfork import JournalEntry

        with self.assertRaises(ValueError):
            JournalEntry(manifest_id="m", operation={}, state="who knows")


class TestManifestFromARealPreview(unittest.TestCase):
    """B-01: the manifest describes what was actually previewed, not a retelling.

    Driven by a real ParallelWorld preview over a real temporary workspace, so this
    fails if the bridge ever starts describing operations the preview did not produce.
    """

    def _workspace(self):
        import tempfile
        from pathlib import Path

        from actionmesh.agent.paths import Workspace

        root = tempfile.mkdtemp(prefix="rf-manifest-")
        Path(root, "notes.md").write_text("original\n", encoding="utf-8")
        return Workspace(root), root

    def test_the_manifest_carries_the_previews_own_operations(self) -> None:
        from actionmesh.agent import parallelworld
        from actionmesh.agent.realityfork import from_preview

        workspace, _ = self._workspace()
        record, _summary = parallelworld.preview(
            workspace, [{"op": "edit", "path": "notes.md", "find": "original", "replace": "changed"}]
        )
        manifest = from_preview(record, project_id="proj-1", device_id="laptop-1")
        self.assertEqual(manifest.preview_id, record.preview_id)
        self.assertEqual(manifest.operations, record.operations)
        self.assertEqual(manifest.scope, "proj-1")
        self.assertEqual(manifest.device_id, "laptop-1")

    def test_a_captured_original_makes_the_write_compensatable(self) -> None:
        from actionmesh.agent import parallelworld
        from actionmesh.agent.realityfork import Reversibility, from_preview

        workspace, _ = self._workspace()
        record, _ = parallelworld.preview(
            workspace, [{"op": "edit", "path": "notes.md", "find": "original", "replace": "changed"}]
        )
        manifest = from_preview(record)
        # The preview snapshotted notes.md, so its original bytes are available.
        self.assertIn("notes.md", manifest.captured)
        self.assertIs(manifest.reversibility, Reversibility.COMPENSATABLE)

    def test_creating_a_new_file_is_reversible_and_has_nothing_to_restore(self) -> None:
        from actionmesh.agent import parallelworld
        from actionmesh.agent.realityfork import Reversibility, from_preview

        workspace, _ = self._workspace()
        record, _ = parallelworld.preview(
            workspace, [{"op": "create", "path": "new.md", "content": "hi\n"}]
        )
        manifest = from_preview(record)
        self.assertIs(manifest.reversibility, Reversibility.REVERSIBLE)

    def test_a_modified_file_after_preview_is_caught_by_freshness(self) -> None:
        # The preview's digest is of what was previewed; a changed file means a changed
        # operation set, so the approval cannot carry over.
        from actionmesh.agent import parallelworld
        from actionmesh.agent.realityfork import check_freshness, from_preview

        workspace, _ = self._workspace()
        record, _ = parallelworld.preview(
            workspace, [{"op": "edit", "path": "notes.md", "find": "original", "replace": "changed"}]
        )
        manifest = from_preview(record)
        self.assertTrue(check_freshness(manifest, current_operations=manifest.operations).ok)
        self.assertFalse(
            check_freshness(
                manifest,
                current_operations=[{"op": "trash", "path": "notes.md"}],
            ).ok
        )
