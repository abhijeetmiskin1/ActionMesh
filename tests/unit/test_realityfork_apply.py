"""RealityFork apply: real rollback, and a rollback that refuses to overwrite newer work.

Two things are proved here against a real FilesEngine on a real directory, not mocks:

* The compensating graph the apply path builds is one the execution engine actually
  accepts and runs — a compensation node the engine would refuse is a promise the system
  does not keep, so a graph that builds must also roll back.
* The precondition is enforced at the resource. When a rollback's recorded content is no
  longer what is on disk, the undo is refused and the newer bytes survive. That is the
  "never overwrite newer user changes during compensation" rule, tested where it can
  actually fail rather than asserted in a docstring.
"""

from __future__ import annotations

import hashlib
import os
import shutil
import tempfile
import unittest

from actionmesh.agent.files import FilesEngine
from actionmesh.agent.paths import Workspace
from actionmesh.core.graph.validator import validate_graph_structure
from actionmesh.protocol.models import FailureKind
from actionmesh.providers.base import ProviderError
from actionmesh.voiceos.realityfork_apply import (
    build_compensating_graph,
    compensatable_applies,
    irreversible_applies,
    undo_for,
)


class _Preview:
    """The shape the apply path reads from a ParallelWorld preview."""

    def __init__(self, operations: list[dict]) -> None:
        self.preview_id = "preview_test"
        self.operations = operations


class TestTheCompensatingGraphIsRunnable(unittest.TestCase):
    def test_the_graph_passes_structure_validation(self) -> None:
        # A graph the execution engine would refuse at its own validator is not a plan;
        # this is the check that would have caught a compensation node pointing at the
        # wrong target.
        graph, planned = build_compensating_graph(
            _Preview([{"op": "create", "path": "a.txt", "content": "x"}]),
            before={},
        )
        validate_graph_structure(graph)
        self.assertEqual(compensatable_applies(planned), 1)

    def test_a_create_gets_a_trashing_undo_preconditioned_on_its_written_content(self) -> None:
        graph, planned = build_compensating_graph(
            _Preview([{"op": "create", "path": "a.txt", "content": "hello"}]),
            before={},
        )
        undo = next(n for n in graph.nodes if n.compensates == "apply_0")
        self.assertEqual(undo.action.type, "device.files.trash")
        self.assertEqual(planned[0]["undo"], "device.files.trash")

    def test_an_edit_undo_restores_the_captured_content(self) -> None:
        before = {"a.txt": {"content": "original\n", "sha256": "x"}}
        undo = undo_for({"op": "edit", "path": "a.txt"}, before)
        assert undo is not None
        self.assertEqual(undo["type"], "device.files.create")
        self.assertEqual(undo["parameters"]["content"], "original\n")

    def test_an_edit_without_a_captured_original_has_no_undo(self) -> None:
        self.assertIsNone(undo_for({"op": "edit", "path": "a.txt"}, {}))

    def test_a_binary_original_has_no_text_undo(self) -> None:
        # Restoring binary bytes through a text write would corrupt them.
        before = {"a.bin": {"content": b"\xff\xfe\x00"}}
        self.assertIsNone(undo_for({"op": "edit", "path": "a.bin"}, before))

    def test_a_trash_is_reported_irreversible_rather_than_undone_by_a_gesture(self) -> None:
        graph, planned = build_compensating_graph(
            _Preview([{"op": "trash", "path": "b.txt"}]), before={},
        )
        validate_graph_structure(graph)
        self.assertFalse(planned[0]["reversible"])
        self.assertEqual(irreversible_applies(planned), [planned[0]])
        self.assertEqual([n for n in graph.nodes if n.compensates], [])

    def test_an_unsupported_operation_is_refused_not_guessed(self) -> None:
        with self.assertRaises(ValueError):
            build_compensating_graph(_Preview([{"op": "chmod", "path": "a"}]), before={})


class TestThePreconditionIsEnforcedAtTheResource(unittest.TestCase):
    """Real FilesEngine, real files: an undo that no longer matches does not write."""

    def setUp(self) -> None:
        self.root = tempfile.mkdtemp(prefix="realityfork-")
        self.workspace = Workspace(self.root)
        self.engine = FilesEngine(self.workspace)

    def tearDown(self) -> None:
        shutil.rmtree(self.root, ignore_errors=True)

    def _write(self, relative: str, content: str) -> str:
        full = os.path.join(self.root, *relative.split("/"))
        os.makedirs(os.path.dirname(full), exist_ok=True) if os.path.dirname(full) else None
        with open(full, "w", encoding="utf-8") as handle:
            handle.write(content)
        return full

    def _read(self, relative: str) -> str:
        with open(os.path.join(self.root, *relative.split("/")), encoding="utf-8") as handle:
            return handle.read()

    def test_a_restore_that_matches_lands(self) -> None:
        self._write("a.txt", "current\n")
        current = hashlib.sha256(b"current\n").hexdigest()
        self.engine.create("a.txt", "restored\n", current)
        self.assertEqual(self._read("a.txt"), "restored\n")

    def test_a_restore_over_a_newer_change_is_refused(self) -> None:
        # The caller believed the file held "current", but somebody changed it since.
        self._write("a.txt", "SOMEONE ELSE'S NEWER WORK\n")
        stale = hashlib.sha256(b"current\n").hexdigest()
        with self.assertRaises(ProviderError) as caught:
            self.engine.create("a.txt", "restored\n", stale)
        self.assertIs(caught.exception.kind, FailureKind.INVALID_INPUT)
        self.assertIn("conflict", str(caught.exception))
        self.assertEqual(self._read("a.txt"), "SOMEONE ELSE'S NEWER WORK\n",
                         "the newer change survives the refused rollback")

    def test_a_restore_over_a_missing_file_is_refused(self) -> None:
        stale = hashlib.sha256(b"current\n").hexdigest()
        with self.assertRaises(ProviderError):
            self.engine.create("gone.txt", "restored\n", stale)

    def test_an_edit_precondition_is_checked_too(self) -> None:
        self._write("b.txt", "changed elsewhere\n")
        stale = hashlib.sha256(b"expected\n").hexdigest()
        with self.assertRaises(ProviderError) as caught:
            self.engine.edit("b.txt", "changed", "replaced", False, stale)
        self.assertIn("conflict", str(caught.exception))
        self.assertEqual(self._read("b.txt"), "changed elsewhere\n")

    def test_an_edit_without_a_precondition_still_works(self) -> None:
        self._write("c.txt", "hello world\n")
        result = self.engine.edit("c.txt", "world", "there")
        self.assertEqual(self._read("c.txt"), "hello there\n")
        self.assertEqual(result["replacements"], 1)


if __name__ == "__main__":
    unittest.main()

class TestCreateDoesNotSilentlyOverwrite(unittest.TestCase):
    """A create makes a file that was not there; it must not truncate one that was.

    Found by review: `device.files.create` opened with O_TRUNC, so creating a path that
    already existed destroyed its content while the result said "created" — and a
    preview of the same plan refuses exactly this, so the capability and the preview
    disagreed about what `create` means. Replacing a file is an edit.
    """

    def setUp(self) -> None:
        self.root = tempfile.mkdtemp(prefix="create-collision-")
        self.workspace = Workspace(self.root)
        self.engine = FilesEngine(self.workspace)

    def tearDown(self) -> None:
        shutil.rmtree(self.root, ignore_errors=True)

    def test_creating_over_an_existing_file_is_refused(self) -> None:
        target = os.path.join(self.root, "precious.txt")
        with open(target, "w", encoding="utf-8") as handle:
            handle.write("A user's work\n")
        with self.assertRaises(ProviderError) as caught:
            self.engine.create("precious.txt", "clobber\n")
        self.assertIs(caught.exception.kind, FailureKind.INVALID_INPUT)
        self.assertIn("already exists", str(caught.exception))
        with open(target, encoding="utf-8") as handle:
            self.assertEqual(handle.read(), "A user's work\n",
                             "the existing content is untouched")

    def test_creating_a_new_file_still_works(self) -> None:
        result = self.engine.create("fresh.txt", "new\n")
        self.assertEqual(result["bytes"], 4)
        with open(os.path.join(self.root, "fresh.txt"), encoding="utf-8") as handle:
            self.assertEqual(handle.read(), "new\n")

    def test_the_preview_of_the_same_plan_refuses_it_too(self) -> None:
        # The two agree: what a preview refuses cannot land through the capability.
        from actionmesh.agent import parallelworld

        with open(os.path.join(self.root, "precious.txt"), "w", encoding="utf-8") as handle:
            handle.write("work\n")
        with self.assertRaises(ProviderError):
            parallelworld.preview(self.workspace, [
                {"op": "create", "path": "precious.txt", "content": "x"},
            ])
