"""A person can undo a settled, still-applicable file apply.

Rollback already runs automatically inside an apply that fails. What these tests hold is
the other half: after a *successful* apply, a person asks to put one file back, and the
system does it only when it can prove three things — that the operation settled with an
observed digest, that the file is still what the apply wrote, and that the captured
original is available. Each is a refusal with its own reason, and the refusal points are
exercised here so a regression in any of them fails loudly rather than silently restoring
over somebody's newer work.

The first test is a regression for the defect that made all of this dead code: the apply
route read the produced digest from a node key the executor never emits, so every success
was journalled ``uncertain`` and no apply was ever compensation-eligible.
"""

from __future__ import annotations

import contextlib
import hashlib
import json
import os
import shutil
import tempfile
import unittest
from pathlib import Path

from fastapi.testclient import TestClient

from actionmesh.api import create_app

LOCAL = ("127.0.0.1", 45210)
RELEASE = "release.txt"
ORIGINAL = "candidate build\n"
READY = "ready build\n"


def _sha(text: str) -> str:
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


class _Case(unittest.TestCase):
    """A real app on a temp workspace, with the standing policy and consents an apply needs.

    The policy file lives outside the workspace: a preview snapshots the workspace, and a
    policy file inside it would change the very hashes the assertions compare.
    """

    def setUp(self) -> None:
        for name in ("ACTIONMESH_AGENT", "ACTIONMESH_ALLOW_SHELL", "ACTIONMESH_POLICY_FILE"):
            os.environ.pop(name, None)
            self.addCleanup(os.environ.pop, name, None)
        self.workspace = Path(tempfile.mkdtemp(prefix="compensation-ws-"))
        self.addCleanup(shutil.rmtree, self.workspace, True)
        policy_dir = Path(tempfile.mkdtemp(prefix="compensation-policy-"))
        self.addCleanup(shutil.rmtree, policy_dir, True)
        policy = policy_dir / "policy.json"
        policy.write_text(json.dumps({"rules": [
            {"action": "device.files.preview_plan", "decision": "allow"},
            {"action": "device.files.edit", "decision": "allow"},
            {"action": "device.files.create", "decision": "allow"},
            {"action": "device.files.trash", "decision": "allow"},
        ]}), encoding="utf-8")
        os.environ["ACTIONMESH_AGENT"] = "1"
        os.environ["ACTIONMESH_WORKSPACE_ROOT"] = str(self.workspace)
        # The audit database is outside the workspace for the same reason as the policy.
        os.environ["ACTIONMESH_AUDIT_DB"] = str(policy_dir / "audit.db")
        os.environ["ACTIONMESH_POLICY_FILE"] = str(policy)
        self.addCleanup(os.environ.pop, "ACTIONMESH_WORKSPACE_ROOT", None)
        self.addCleanup(os.environ.pop, "ACTIONMESH_AUDIT_DB", None)
        (self.workspace / RELEASE).write_text(ORIGINAL, encoding="utf-8")
        self.app = create_app()
        self.stack = contextlib.ExitStack()
        self.addCleanup(self.stack.close)
        self.client = self.stack.enter_context(TestClient(self.app, client=LOCAL))
        self.store = self.app.state.mission_store
        if self.store is None:
            self.skipTest("the mission store did not open in this environment")
        for scope in ("file.read", "file.write"):
            granted = self.client.post("/consents", json={
                "actor_id": "voiceos-local", "scope": scope, "max_risk": "high",
            })
            assert granted.status_code == 200, granted.text

    # -- helpers ----------------------------------------------------------
    def _preview(self, operation: dict | None = None) -> str:
        operation = operation or {
            "op": "edit", "path": RELEASE, "find": "candidate", "replace": "ready",
        }
        response = self.client.post("/parallelworld/previews", json={
            "actor": {"id": "voiceos-local"}, "operations": [operation],
        })
        assert response.status_code == 200, response.text
        assert response.json()["state"] == "success", response.text
        preview_id = response.json()["preview_id"]
        assert preview_id
        return preview_id

    def _apply(self, preview_id: str) -> dict:
        response = self.client.post(
            f"/parallelworld/previews/{preview_id}/apply",
            json={"actor": {"id": "voiceos-local"}, "project_id": None},
        )
        assert response.status_code == 200, response.text
        return self._approve_all(response.json())

    def _approve_all(self, run: dict) -> dict:
        """Drive a parked run to a terminal state through the real approval route."""
        for _ in range(10):
            if run.get("state") != "waiting_permission":
                return run
            pending = next(
                (entry for entry in self.client.get("/approvals").json()
                 if entry["execution_id"] == run["execution_id"]),
                None,
            )
            if pending is None:
                return run
            action = pending["actions"][0]
            answer = self.client.post("/approvals", json={
                "action_id": action["action_id"], "action_type": action["action_type"],
                "execution_id": run["execution_id"], "status": "approved",
            })
            assert answer.status_code == 200, answer.text
            if not answer.json().get("execution"):
                return run
            run = answer.json()["execution"]
        return run

    def _journal_row(self, preview_id: str) -> dict:
        rows = self.store.operations_for(preview_id)
        assert len(rows) == 1, rows
        return rows[0]

    def _original_digest(self) -> str:
        return hashlib.sha256(ORIGINAL.encode("utf-8")).hexdigest()


class TestASuccessfulApplyIsSettledAndCompensatable(_Case):
    def test_an_apply_settles_verified_with_the_digest_it_wrote(self) -> None:
        # (a) The regression: the digest is read from the executor's `result.sha256`.
        preview_id = self._preview()
        run = self._apply(preview_id)
        self.assertEqual(run["state"], "success", run)
        self.assertEqual((self.workspace / RELEASE).read_text(encoding="utf-8"), READY)
        row = self._journal_row(preview_id)
        self.assertEqual(row["state"], "verified", row)
        self.assertEqual(
            row["operation"].get("after_digest"), _sha(READY),
            "the applied digest is the one the file now holds, not an empty string",
        )

    def test_a_settled_apply_is_compensation_eligible(self) -> None:
        # (b) Eligibility is the journal's answer, computed from the settled row.
        from actionmesh.voiceos.effect_journal import compensation_eligibility

        preview_id = self._preview()
        self._apply(preview_id)
        current = hashlib.sha256((self.workspace / RELEASE).read_bytes()).hexdigest()
        verdict = compensation_eligibility(
            self.store, manifest_id=preview_id, path=RELEASE, current_digest=current,
        )
        self.assertTrue(verdict["eligible"], verdict["reason"])
        self.assertEqual(verdict["restore"], ORIGINAL)


class TestAPersonCanRequestCompensation(_Case):
    def test_compensation_restores_the_original_content_and_digest(self) -> None:
        # (c) The full request: build the undo, run it through the engine, verify the file.
        preview_id = self._preview()
        self._apply(preview_id)
        response = self.client.post("/parallelworld/compensations", json={
            "actor": {"id": "voiceos-local"}, "preview_id": preview_id, "path": RELEASE,
        })
        self.assertEqual(response.status_code, 200, response.text)
        run = self._approve_all(response.json())
        self.assertEqual(run["state"], "success", run)
        self.assertEqual((self.workspace / RELEASE).read_text(encoding="utf-8"), ORIGINAL)
        self.assertEqual(
            hashlib.sha256((self.workspace / RELEASE).read_bytes()).hexdigest(),
            self._original_digest(),
        )
        # The route settles the compensation's own journal row from what it observed.
        verify = self.client.post(
            f"/parallelworld/compensations/{preview_id}/verify",
            json={"actor": {"id": "voiceos-local"}, "path": RELEASE},
        )
        self.assertEqual(verify.status_code, 200, verify.text)
        verification = verify.json()["independent_verification"]
        self.assertTrue(verification["verified"], verification)
        self.assertEqual(verification["expected_sha256"], self._original_digest())
        self.assertEqual(verification["restored_sha256"], self._original_digest())

    def test_compensation_is_refused_when_the_file_changed_after_the_apply(self) -> None:
        # (d) A newer change is a conflict for a person, never an overwrite.
        preview_id = self._preview()
        self._apply(preview_id)
        (self.workspace / RELEASE).write_text("someone changed this\n", encoding="utf-8")
        response = self.client.post("/parallelworld/compensations", json={
            "actor": {"id": "voiceos-local"}, "preview_id": preview_id, "path": RELEASE,
        })
        self.assertEqual(response.status_code, 409, response.text)
        self.assertIn("changed since", response.json()["detail"])
        self.assertEqual(
            (self.workspace / RELEASE).read_text(encoding="utf-8"), "someone changed this\n",
            "the refusal left the newer content untouched",
        )

    def test_compensation_for_an_unknown_or_unsettled_operation_is_refused(self) -> None:
        # (e) Not a 500: an unknown preview is 404, a preview with no settled operation
        # is refused with a reason, and a missing path is a validation error.
        unknown = self.client.post("/parallelworld/compensations", json={
            "actor": {"id": "voiceos-local"}, "preview_id": "does-not-exist", "path": RELEASE,
        })
        self.assertEqual(unknown.status_code, 404, unknown.text)

        # A preview that was never applied has no recorded operation for this path.
        preview_id = self._preview()
        unsettled = self.client.post("/parallelworld/compensations", json={
            "actor": {"id": "voiceos-local"}, "preview_id": preview_id, "path": RELEASE,
        })
        self.assertEqual(unsettled.status_code, 404, unsettled.text)
        self.assertIn("no recorded operation", unsettled.json()["detail"])

        missing = self.client.post("/parallelworld/compensations", json={
            "actor": {"id": "voiceos-local"}, "preview_id": preview_id,
        })
        self.assertEqual(missing.status_code, 422, missing.text)


if __name__ == "__main__":
    unittest.main()