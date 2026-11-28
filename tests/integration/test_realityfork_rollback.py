"""An apply that fails part way actually rolls back the effects it can.

This is the claim that matters for RealityFork: not that a compensation node can be
built, but that the *engine* runs it against a real filesystem when a later operation
fails, and that the file ends up as it was. Anything less is a plan to roll back rather
than a rollback.

The failing operation is a create of a file that already exists — the create refuses to
overwrite, so it fails after the first create has landed. That makes the forward effect
deterministic and the rollback the only way the workspace returns to its original state.
"""

from __future__ import annotations

import os
import shutil
import tempfile
import unittest

from fastapi.testclient import TestClient

from actionmesh.api import create_app
from actionmesh.core.permissions import PermissionGrant, PolicyContext
from actionmesh.protocol.models import ApprovalRequest, Identity, Policy, PolicyRule, RiskLevel
from actionmesh.voiceos.realityfork_apply import build_compensating_graph


class _Preview:
    def __init__(self, operations: list[dict]) -> None:
        self.preview_id = "preview_rollback"
        self.operations = operations


def _context(actions: list[str]) -> PolicyContext:
    return PolicyContext(
        actor=Identity(id="voiceos-local"),
        grants=[PermissionGrant(scope=scope, max_risk=RiskLevel.CRITICAL)
                for scope in ("file.write", "file.read", "file.delete")],
        policy=Policy(rules=[
            PolicyRule(action=name, decision="allow") for name in actions
        ]),
        # HIGH-risk writes are approved explicitly here, the way the desktop app's
        # approval step does. The test is about rollback, not about the approval flow —
        # which is covered by its own suite.
        allow_high_risk=True,
    )


def _run(engine: object, graph: object) -> object:
    """Execute the graph, approving any node the policy still parks."""
    import asyncio

    context = _context([node.action.type for node in graph.nodes if node.action is not None])
    result = asyncio.run(engine.execute(graph, context))
    if result.state.value != "waiting_permission":
        return result
    for entry in engine.awaiting_approval():
        for candidate in entry.get("actions", []):
            engine.submit_approval(ApprovalRequest(
                action_id=str(candidate["action_id"]), status="approved",
            ))
    return asyncio.run(engine.resume(result.execution_id))


class TestAFailedApplyRollsBack(unittest.TestCase):
    def test_the_earlier_create_is_undone_when_a_later_one_fails(self) -> None:

        root = tempfile.mkdtemp(prefix="rollback-")
        self.addCleanup(shutil.rmtree, root, True)
        # The blocker: a copy whose destination already exists. `device.files.copy`
        # refuses to overwrite, so it fails *after* the edit has landed — which makes the
        # rollback the only way the file returns to its original content.
        with open(os.path.join(root, "release.txt"), "w", encoding="utf-8") as handle:
            handle.write("candidate build\n")
        with open(os.path.join(root, "artifact.txt"), "w", encoding="utf-8") as handle:
            handle.write("artifact\n")
        with open(os.path.join(root, "occupied.txt"), "w", encoding="utf-8") as handle:
            handle.write("present\n")

        graph, _planned = build_compensating_graph(
            _Preview([
                {"op": "edit", "path": "release.txt", "find": "candidate", "replace": "ready"},
                {"op": "copy", "path": "artifact.txt", "to": "occupied.txt"},
            ]),
            before={"release.txt": {"content": "candidate build\n"}},
        )
        self.assertTrue(any(node.compensation is not None for node in graph.nodes),
                        "the edit carries an undo")

        os.environ["ACTIONMESH_AGENT"] = "1"
        os.environ["ACTIONMESH_WORKSPACE_ROOT"] = root
        self.addCleanup(os.environ.pop, "ACTIONMESH_AGENT", None)
        self.addCleanup(os.environ.pop, "ACTIONMESH_WORKSPACE_ROOT", None)

        client = TestClient(create_app(), client=("127.0.0.1", 45124))
        with client:
            engine = client.app.state.engine
            result = _run(engine, graph)
            self.assertNotEqual(result.state.value, "success")
            self.assertTrue(result.compensations, "the engine attempted a compensation")
            # The workspace is back to what it was: the edit was undone and the file the
            # failing operation targeted is untouched.
            with open(os.path.join(root, "release.txt"), encoding="utf-8") as handle:
                self.assertEqual(handle.read(), "candidate build\n",
                                 "the edit was rolled back to its captured content")
            with open(os.path.join(root, "occupied.txt"), encoding="utf-8") as handle:
                self.assertEqual(handle.read(), "present\n",
                                 "the file the failing operation targeted is unchanged")

    def test_an_irreversible_operation_is_reported_not_silently_skipped(self) -> None:

        root = tempfile.mkdtemp(prefix="rollback-irrev-")
        self.addCleanup(shutil.rmtree, root, True)
        with open(os.path.join(root, "keep.txt"), "w", encoding="utf-8") as handle:
            handle.write("original\n")
        with open(os.path.join(root, "artifact.txt"), "w", encoding="utf-8") as handle:
            handle.write("artifact\n")
        with open(os.path.join(root, "occupied.txt"), "w", encoding="utf-8") as handle:
            handle.write("present\n")

        graph, _planned = build_compensating_graph(
            _Preview([
                {"op": "trash", "path": "keep.txt"},
                {"op": "copy", "path": "artifact.txt", "to": "occupied.txt"},
            ]),
            before={},
        )
        os.environ["ACTIONMESH_AGENT"] = "1"
        os.environ["ACTIONMESH_WORKSPACE_ROOT"] = root
        self.addCleanup(os.environ.pop, "ACTIONMESH_AGENT", None)
        self.addCleanup(os.environ.pop, "ACTIONMESH_WORKSPACE_ROOT", None)

        client = TestClient(create_app(), client=("127.0.0.1", 45125))
        with client:
            engine = client.app.state.engine
            result = _run(engine, graph)
            # The trash had no undo declared, so there is nothing for the engine to
            # pretend it reversed; the result must not read as a clean rollback.
            self.assertNotEqual(result.state.value, "success")
            standalone = [n for n in graph.nodes if n.compensates == "apply_0"]
            self.assertEqual(standalone, [], "a trash declares no undo")


if __name__ == "__main__":
    unittest.main()

class TestARollbackWillNotOverwriteNewerWork(unittest.TestCase):
    """The conflict rule, exercised through a real failed apply.

    A person edits the file between the apply and its rollback. The undo must refuse, and
    their change must survive — an automatic rollback that clobbers newer work is worse
    than leaving the operation uncompensated.
    """

    def test_an_undo_over_a_newer_change_is_refused_and_the_change_survives(self) -> None:

        root = tempfile.mkdtemp(prefix="rollback-conflict-")
        self.addCleanup(shutil.rmtree, root, True)
        with open(os.path.join(root, "release.txt"), "w", encoding="utf-8") as handle:
            handle.write("candidate build\n")
        with open(os.path.join(root, "artifact.txt"), "w", encoding="utf-8") as handle:
            handle.write("artifact\n")
        with open(os.path.join(root, "occupied.txt"), "w", encoding="utf-8") as handle:
            handle.write("present\n")

        graph, _planned = build_compensating_graph(
            _Preview([
                {"op": "edit", "path": "release.txt", "find": "candidate", "replace": "ready"},
                {"op": "copy", "path": "artifact.txt", "to": "occupied.txt"},
            ]),
            before={"release.txt": {"content": "candidate build\n"}},
        )
        os.environ["ACTIONMESH_AGENT"] = "1"
        os.environ["ACTIONMESH_WORKSPACE_ROOT"] = root
        self.addCleanup(os.environ.pop, "ACTIONMESH_AGENT", None)
        self.addCleanup(os.environ.pop, "ACTIONMESH_WORKSPACE_ROOT", None)

        client = TestClient(create_app(), client=("127.0.0.1", 45134))
        with client:
            engine = client.app.state.engine
            provider = next(
                p for p in engine.providers
                if hasattr(p, "files") and getattr(p, "files", None) is not None
            )
            original = provider.files.edit

            def edit_then_conflict(path: str, find: str, replace: str,
                                   all: bool = False, expected_sha256: str = ""):
                result = original(path, find, replace, all, expected_sha256)
                if not expected_sha256:
                    # A person saves over the file after the apply wrote it, but before
                    # the rollback runs.
                    with open(os.path.join(root, "release.txt"), "w", encoding="utf-8") as handle:
                        handle.write("a person's newer edit\n")
                return result

            provider.files.edit = edit_then_conflict  # type: ignore[method-assign]
            try:
                result = _run(engine, graph)
            finally:
                provider.files.edit = original  # type: ignore[method-assign]

            self.assertNotEqual(result.state.value, "success")
            with open(os.path.join(root, "release.txt"), encoding="utf-8") as handle:
                self.assertEqual(handle.read(), "a person's newer edit\n",
                                 "the rollback refused and the newer work survived")
