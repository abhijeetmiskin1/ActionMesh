from __future__ import annotations

import hashlib

from fastapi.testclient import TestClient

from actionmesh.agent import parallelworld
from actionmesh.agent.parallelworld import get_preview
from actionmesh.api import create_app


def _grant(client: TestClient, scope: str, risk: str = "high") -> None:
    response = client.post("/consents", json={
        "actor_id": "voiceos-local", "scope": scope, "max_risk": risk,
    })
    assert response.status_code == 200, response.text


def _allow_preview(monkeypatch, tmp_path) -> None:
    """Give the deployment a standing policy that permits the file capabilities.

    A preview and an apply run under the deployment's standing policy and the actor's
    consents — not under rules the route writes for itself. Without this the capability
    is correctly denied, so a test that wants one has to set up what a real deployment
    would.

    `monkeypatch` rather than `os.environ`: an environment variable set directly here
    survived this module and changed the behaviour of later test files in the same run,
    which is how a suite passes alone and fails together.
    """
    import json
    import tempfile
    from pathlib import Path

    # Outside the workspace: a preview snapshots the workspace, and a policy file inside
    # it would change the very hashes the test compares.
    policy = Path(tempfile.mkdtemp(prefix="preview-policy-")) / "policy.json"
    policy.write_text(json.dumps({"rules": [
        {"action": "device.files.preview_plan", "decision": "allow"},
        {"action": "device.files.edit", "decision": "allow"},
        {"action": "device.files.copy", "decision": "allow"},
        {"action": "device.files.create", "decision": "allow"},
        {"action": "device.files.trash", "decision": "allow"},
    ]}), encoding="utf-8")
    monkeypatch.setenv("ACTIONMESH_POLICY_FILE", str(policy))


def test_parallelworld_preview_apply_through_engine_and_approval(tmp_path, monkeypatch) -> None:
    monkeypatch.setenv("ACTIONMESH_AGENT", "1")
    monkeypatch.setenv("ACTIONMESH_WORKSPACE_ROOT", str(tmp_path))
    release = tmp_path / "release.txt"
    candidate = tmp_path / "candidate.txt"
    release.write_text("candidate build\n", encoding="utf-8")
    candidate.write_text("artifact\n", encoding="utf-8")
    before = {p.name: hashlib.sha256(p.read_bytes()).hexdigest() for p in tmp_path.iterdir()}

    _allow_preview(monkeypatch, tmp_path)
    with TestClient(create_app(), client=("127.0.0.1", 45123)) as client:
        _grant(client, "file.read")
        _grant(client, "file.write")
        operations = [
            {"op": "edit", "path": "release.txt", "find": "candidate", "replace": "ready"},
            {"op": "copy", "path": "candidate.txt", "to": "candidate-copy.txt"},
        ]
        preview = client.post("/parallelworld/previews", json={
            "actor": {"id": "voiceos-local"}, "operations": operations,
        })
        assert preview.status_code == 200, preview.text
        preview_body = preview.json()
        assert preview_body["state"] == "success"
        assert preview_body["preview_id"]
        assert {p.name: hashlib.sha256(p.read_bytes()).hexdigest() for p in tmp_path.iterdir()} == before
        saved = client.get(f"/parallelworld/previews/{preview_body['preview_id']}").json()
        assert saved["source_unchanged_during_preview"]
        assert "operations" not in saved
        assert "diff" not in saved
        assert "+ready build" in get_preview(preview_body["preview_id"]).diff
        assert client.get("/parallelworld/previews").json()[0]["preview_id"] == preview_body["preview_id"]

        applied = client.post(
            f"/parallelworld/previews/{preview_body['preview_id']}/apply",
            json={"actor": {"id": "voiceos-local"}, "project_id": None},
        )
        assert applied.status_code == 200, applied.text
        run = applied.json()
        assert run["state"] == "waiting_permission", run
        # Earlier medium-risk steps must remain gated behind a pending HIGH-risk
        # edit; a parked graph cannot run ahead of its named approval.
        assert not (tmp_path / "candidate-copy.txt").exists()
        pending_state = client.get(f"/executions/{run['execution_id']}").json()
        assert len(pending_state["results"]) == 1
        while run["state"] == "waiting_permission":
            pending = next(item for item in client.get("/approvals").json()
                           if item["execution_id"] == run["execution_id"])
            action = next(action for action in pending["actions"]
                           if action["action_type"] == "device.files.edit")
            answer = client.post("/approvals", json={
                "action_id": action["action_id"], "action_type": action["action_type"],
                "execution_id": run["execution_id"], "status": "approved",
            })
            assert answer.status_code == 200, answer.text
            if answer.json().get("execution"):
                run = answer.json()["execution"]
        assert run["state"] == "success", run
        saved = client.get(f"/parallelworld/previews/{preview_body['preview_id']}").json()
        assert saved["execution"]["state"] == "success"
        assert saved["source_current"]
        assert saved["final_outcome"] == "VERIFIED"
        event_count = len(saved["events"])
        assert any(event["state"] == "PREVIEWED" for event in saved["events"])
        assert saved["events"][-1]["state"] == "SUCCESS"
        refreshed = client.get(f"/parallelworld/previews/{preview_body['preview_id']}").json()
        assert len(refreshed["events"]) == event_count  # reconciliation is idempotent
        assert all(item.get("verified") is True for item in saved["execution"]["results"].values()
                   if item.get("action_type"))
        assert release.read_text(encoding="utf-8") == "ready build\n"
        assert (tmp_path / "candidate-copy.txt").read_text(encoding="utf-8") == "artifact\n"


def test_parallelworld_without_read_permission_waits_without_snapshot_write(tmp_path, monkeypatch) -> None:
    monkeypatch.setenv("ACTIONMESH_AGENT", "1")
    monkeypatch.setenv("ACTIONMESH_WORKSPACE_ROOT", str(tmp_path))
    source = tmp_path / "release.txt"
    source.write_text("candidate", encoding="utf-8")
    _allow_preview(monkeypatch, tmp_path)
    with TestClient(create_app(), client=("127.0.0.1", 45123)) as client:
        response = client.post("/parallelworld/previews", json={
            "actor": {"id": "voiceos-local"},
            "operations": [{"op": "edit", "path": "release.txt", "find": "candidate", "replace": "ready"}],
        })
        assert response.status_code == 200, response.text
        assert response.json()["state"] == "denied"
        assert response.json()["preview_id"] == ""
        assert source.read_text(encoding="utf-8") == "candidate"


def test_parallelworld_api_rejects_stale_preview_before_dispatch(tmp_path, monkeypatch) -> None:
    monkeypatch.setenv("ACTIONMESH_AGENT", "1")
    monkeypatch.setenv("ACTIONMESH_WORKSPACE_ROOT", str(tmp_path))
    source = tmp_path / "release.txt"
    source.write_text("candidate", encoding="utf-8")
    _allow_preview(monkeypatch, tmp_path)
    with TestClient(create_app(), client=("127.0.0.1", 45123)) as client:
        _grant(client, "file.read")
        response = client.post("/parallelworld/previews", json={
            "actor": {"id": "voiceos-local"},
            "operations": [{"op": "edit", "path": "release.txt", "find": "candidate", "replace": "ready"}],
        })
        preview_id = response.json()["preview_id"]
        source.write_text("external update", encoding="utf-8")
        stale = client.post(
            f"/parallelworld/previews/{preview_id}/apply",
            json={"actor": {"id": "voiceos-local"}, "project_id": None},
        )
        assert stale.status_code == 409
        assert "stale preview" in stale.json()["detail"]
        assert source.read_text(encoding="utf-8") == "external update"


def test_parallelworld_persists_project_metadata_and_requires_fresh_shadow_after_restart(tmp_path, monkeypatch) -> None:
    monkeypatch.setenv("ACTIONMESH_AGENT", "1")
    monkeypatch.setenv("ACTIONMESH_WORKSPACE_ROOT", str(tmp_path))
    monkeypatch.setenv("ACTIONMESH_AUDIT_DB", str(tmp_path / "audit.db"))
    repo = tmp_path / "repo"
    repo.mkdir()
    source = repo / "plan.txt"
    source.write_text("before\n", encoding="utf-8")
    _allow_preview(monkeypatch, tmp_path)
    with TestClient(create_app(), client=("127.0.0.1", 45123)) as client:
        project = client.post("/api/v1/projects", json={"path":"repo"}).json()
        (tmp_path / "other").mkdir()
        another_project = client.post("/api/v1/projects", json={"path":"other"}).json()
        _grant(client, "file.read")
        response = client.post("/parallelworld/previews", json={
            "actor":{"id":"voiceos-local"}, "project_id":project["project_id"],
            "operations":[{"op":"edit","path":"plan.txt","find":"before","replace":"after"}],
        })
        assert response.status_code == 200, response.text
        preview_id = response.json()["preview_id"]
        assert preview_id and source.read_text(encoding="utf-8") == "before\n"
        metadata = client.get(f"/parallelworld/previews/{preview_id}").json()
        assert metadata["project_id"] == project["project_id"]
        assert metadata["target_paths"] == ["repo/plan.txt"]
        assert metadata["preview_available"] is True
        assert "content" not in str(metadata)
        wrong_project = client.post(
            f"/parallelworld/previews/{preview_id}/apply",
            json={"actor":{"id":"voiceos-local"}, "project_id":another_project["project_id"]},
        )
        assert wrong_project.status_code == 409
        assert "does not match" in wrong_project.json()["detail"]
        assert source.read_text(encoding="utf-8") == "before\n"
        escaped = client.post("/parallelworld/previews", json={
            "actor":{"id":"voiceos-local"}, "project_id":project["project_id"],
            "operations":[{"op":"edit","path":"../outside.txt","find":"x","replace":"y"}],
        })
        assert escaped.status_code == 422
    # Simulate loss of the volatile shadow store and initialize a fresh backend from the same DB.
    with parallelworld._LOCK:
        parallelworld._PREVIEWS.clear()
    with TestClient(create_app(), client=("127.0.0.1", 45123)) as restarted:
        page = restarted.get(f"/parallelworld/previews?project_id={project['project_id']}").json()
        assert page[0]["preview_id"] == preview_id and page[0]["preview_available"] is False
        historic = restarted.get(f"/parallelworld/previews/{preview_id}").json()
        assert historic["requires_new_preview"] is True
        assert historic["source_current"] is None
        refused = restarted.post(f"/parallelworld/previews/{preview_id}/apply", json={"actor":{"id":"voiceos-local"}, "project_id":project["project_id"]})
        assert refused.status_code == 404
        assert source.read_text(encoding="utf-8") == "before\n"


def test_parallelworld_apply_rejects_project_root_change(tmp_path, monkeypatch) -> None:
    monkeypatch.setenv("ACTIONMESH_AGENT", "1")
    monkeypatch.setenv("ACTIONMESH_WORKSPACE_ROOT", str(tmp_path))
    monkeypatch.setenv("ACTIONMESH_AUDIT_DB", str(tmp_path / "audit.db"))
    repo = tmp_path / "repo"
    repo.mkdir()
    moved = tmp_path / "moved"
    moved.mkdir()
    source = repo / "plan.txt"
    source.write_text("before\n", encoding="utf-8")
    _allow_preview(monkeypatch, tmp_path)
    with TestClient(create_app(), client=("127.0.0.1", 45123)) as client:
        project = client.post("/api/v1/projects", json={"path":"repo"}).json()
        _grant(client, "file.read")
        preview = client.post("/parallelworld/previews", json={
            "actor":{"id":"voiceos-local"}, "project_id":project["project_id"],
            "operations":[{"op":"edit","path":"plan.txt","find":"before","replace":"after"}],
        })
        assert preview.status_code == 200, preview.text
        preview_id = preview.json()["preview_id"]
        store = client.app.state.project_goal_store
        with store.db:
            store.db.execute("UPDATE projects SET root='moved' WHERE project_id=?", (project["project_id"],))
        refused = client.post(f"/parallelworld/previews/{preview_id}/apply", json={
            "actor":{"id":"voiceos-local"}, "project_id":project["project_id"],
        })
        assert refused.status_code == 409
        assert "project root changed" in refused.json()["detail"]
        assert source.read_text(encoding="utf-8") == "before\n"


def test_the_apply_route_cannot_authorize_itself(tmp_path, monkeypatch) -> None:
    """Found by review: the apply route wrote its own allow rules.

    It generated `{"policy": {"rules": [...allow...]}}` from the graph it had just built,
    and `_context` honoured a payload-supplied policy — so a HIGH-risk file write and a
    rollback could run with no `file.write` consent at all, while an ordinary `/execute`
    of the same capability is denied. The route now runs under the deployment's standing
    policy, so it is refused exactly like anything else.
    """
    import json
    import tempfile
    from pathlib import Path

    monkeypatch.setenv("ACTIONMESH_AGENT", "1")
    monkeypatch.setenv("ACTIONMESH_WORKSPACE_ROOT", str(tmp_path))
    policy = Path(tempfile.mkdtemp(prefix="apply-policy-")) / "policy.json"
    policy.write_text(json.dumps({"rules": [
        {"action": "device.files.preview_plan", "decision": "allow"},
        {"action": "device.files.edit", "decision": "allow"},
    ]}), encoding="utf-8")
    monkeypatch.setenv("ACTIONMESH_POLICY_FILE", str(policy))
    source = tmp_path / "release.txt"
    source.write_text("candidate build\n", encoding="utf-8")

    with TestClient(create_app(), client=("127.0.0.1", 45123)) as client:
        # The preview needs file.read, so grant that alone — and deliberately not the
        # file.write an apply needs.
        _grant(client, "file.read")
        preview = client.post("/parallelworld/previews", json={
            "actor": {"id": "voiceos-local"},
            "operations": [{"op": "edit", "path": "release.txt",
                            "find": "candidate", "replace": "ready"}],
        })
        assert preview.status_code == 200, preview.text
        preview_id = preview.json()["preview_id"]
        applied = client.post(
            f"/parallelworld/previews/{preview_id}/apply",
            json={"actor": {"id": "voiceos-local"}, "project_id": None},
        )
        assert applied.status_code == 200, applied.text
        run = applied.json()
        # The apply is refused at the capability, not self-authorized.
        assert run["state"] in {"denied", "failed"}, run.get("state")
        assert source.read_text(encoding="utf-8") == "candidate build\n", \
            "nothing was written without a file.write consent"
