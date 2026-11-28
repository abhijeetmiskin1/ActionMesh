"""Real local project registration and durable independent Goal Contracts."""

from __future__ import annotations

import hashlib
import socket
import sqlite3
import subprocess
import sys
import time
from urllib.request import urlopen

import pytest
from fastapi.testclient import TestClient

from actionmesh.api import create_app
from actionmesh.voiceos.project_goals import ProjectGoalStore


def test_multiple_goals_and_event_pages_survive_store_reopen(tmp_path):
    database = tmp_path / "continuum.db"
    store = ProjectGoalStore(database)
    project = store.register_project(
        name="workspace", root="", kind="folder", kinds=[], scripts=[], owner_id="operator",
    )
    first = store.create_goal(
        project_id=project["project_id"], owner_id="operator", device_id="laptop",
        description="file exists", resource_identity="one.txt", contract_type="file_exists",
        expected={"value": True}, observer="workspace.file.exists", interval_seconds=30,
        recovery={"enabled": False}, attempt_budget=0,
    )
    second = store.create_goal(
        project_id=project["project_id"], owner_id="operator", device_id="laptop",
        description="app running", resource_identity="TextEdit", contract_type="app_running",
        expected={"value": True}, observer="macos.application.running", interval_seconds=60,
        recovery={"enabled": False}, attempt_budget=0,
    )
    assert first["goal_id"] != second["goal_id"]
    for _ in range(45):
        store.record_observation(
            first["goal_id"], observer="workspace.file.exists", target_identity="one.txt",
            expected={"value": True}, observed={"exists": False}, verdict="VIOLATED",
            fresh_until="2099-01-01T00:00:00+00:00", execution_id="exec-read",
        )
    store.close()

    reopened = ProjectGoalStore(database)
    assert [row["goal_id"] for row in reopened.list_goals()] == [second["goal_id"], first["goal_id"]]
    assert reopened.get_goal(second["goal_id"])["current_observation"] == "UNKNOWN"
    assert reopened.get_goal(first["goal_id"])["current_observation"] == "VIOLATED"
    page1 = reopened.list_events(first["goal_id"], limit=40, offset=0)
    page2 = reopened.list_events(first["goal_id"], limit=40, offset=40)
    assert len(page1) == 40
    assert len(page2) == 6  # created event plus 45 observations
    assert page1[0]["execution_id"] == "exec-read"
    reopened.close()


def test_existing_database_is_backed_up_before_v8_task_revisions_are_added(tmp_path):
    path = tmp_path / "continuum.db"
    raw = sqlite3.connect(path)
    raw.execute("CREATE TABLE continuum (id INTEGER PRIMARY KEY, body TEXT)")
    raw.execute("INSERT INTO continuum VALUES (1, 'legacy goal')")
    raw.commit()
    raw.close()

    store = ProjectGoalStore(path)
    store.close()

    backups = list(tmp_path.glob("continuum.db.pre-v6-2-*.bak"))
    assert len(backups) == 1
    backup = sqlite3.connect(backups[0])
    assert backup.execute("SELECT body FROM continuum WHERE id=1").fetchone()[0] == "legacy goal"
    backup.close()
    migrated = sqlite3.connect(path)
    assert migrated.execute("SELECT body FROM continuum WHERE id=1").fetchone()[0] == "legacy goal"
    migrated.close()


def test_service_registration_and_http_goal_are_typed_and_project_scoped(tmp_path, monkeypatch):
    monkeypatch.setenv("ACTIONMESH_AGENT", "1")
    monkeypatch.setenv("ACTIONMESH_WORKSPACE_ROOT", str(tmp_path))
    monkeypatch.setenv("ACTIONMESH_AUDIT_DB", str(tmp_path / "audit.db"))
    monkeypatch.setenv("ACTIONMESH_ALLOW_SHELL", "1")
    monkeypatch.delenv("ACTIONMESH_ALLOWED_COMMANDS", raising=False)
    project_dir = tmp_path / "service-repo"
    project_dir.mkdir()
    (project_dir / "health").write_text("ready\n", encoding="utf-8")
    with socket.socket() as probe:
        probe.bind(("127.0.0.1", 0))
        port = probe.getsockname()[1]

    with TestClient(create_app(), client=("127.0.0.1", 12345)) as client:
        project = client.post("/api/v1/projects", json={"path": "service-repo"}).json()
        service_response = client.post(
            f"/api/v1/projects/{project['project_id']}/services",
            json={
                "name": "sample-api", "command": "python3",
                "arguments": ["-m", "http.server", str(port), "--bind", "127.0.0.1"],
                "working_directory": ".", "port": port,
                "health_path": "/health", "expected_status": 200,
            },
        )
        assert service_response.status_code == 200, service_response.text
        service = service_response.json()
        assert service["timeout_ms"] == 1500
        assert service["project_id"] == project["project_id"]
        assert client.get(f"/api/v1/projects/{project['project_id']}/services").json()["services"][0]["service_id"] == service["service_id"]
        goal_response = client.post("/api/v1/goals", json={
            "project_id": project["project_id"], "contract_type": "http_service",
            "resource": service["service_id"], "expected": True,
            "interval_seconds": 10, "monitoring_enabled": False,
            "recovery": {"enabled": True}, "attempt_budget": 2,
        })
        assert goal_response.status_code == 200, goal_response.text
        goal = goal_response.json()
        assert goal["observer"] == "loopback.http.status"
        assert goal["recovery"] == {"enabled": True, "mode": "manual_approval"}
        for scope, risk in (("device.server.read", "low"), ("device.server.control", "high")):
            client.post("/consents", json={
                "actor_id": "voiceos-local", "scope": scope, "max_risk": risk,
            }).raise_for_status()
        first_observation = client.post(f"/api/v1/goals/{goal['goal_id']}/observe")
        assert first_observation.status_code == 200, first_observation.text
        assert first_observation.json()["verdict"] == "VIOLATED"
        proposed = client.post(f"/api/v1/goals/{goal['goal_id']}/recover")
        assert proposed.status_code == 200, proposed.text
        proposal = proposed.json()
        assert proposal["state"] == "awaiting_approval", proposal
        assert proposal["attempt"]["status"] == "PENDING_APPROVAL"
        duplicate = client.post(f"/api/v1/goals/{goal['goal_id']}/recover")
        assert duplicate.status_code == 200, duplicate.text
        assert duplicate.json()["state"] == "already_pending"
        assert duplicate.json()["execution_id"] == proposal["execution_id"]
        waiting = next(
            row for row in client.get("/approvals").json()
            if row["execution_id"] == proposal["execution_id"]
        )
        action = waiting["actions"][0]
        approved = client.post("/approvals", json={
            "action_id": action["action_id"], "action_type": action["action_type"],
            "execution_id": proposal["execution_id"], "status": "approved",
        })
        assert approved.status_code == 200, approved.text
        assert approved.json()["execution"]["state"] == "success"
        verified = client.post(f"/api/v1/goals/{goal['goal_id']}/observe")
        assert verified.status_code == 200, verified.text
        assert verified.json()["verdict"] == "VERIFIED"
        assert verified.json()["observed"]["http_status"] == 200
        process_goal_response = client.post("/api/v1/goals", json={
            "project_id": project["project_id"], "contract_type": "managed_process",
            "resource": service["service_id"], "expected": "running", "interval_seconds": 10,
        })
        assert process_goal_response.status_code == 200, process_goal_response.text
        process_goal = process_goal_response.json()
        assert process_goal["observer"] == "actionmesh.managed_process.lifecycle"
        process_observation = client.post(f"/api/v1/goals/{process_goal['goal_id']}/observe")
        assert process_observation.status_code == 200, process_observation.text
        assert process_observation.json()["verdict"] == "VERIFIED"
        assert process_observation.json()["observed"]["condition"] == "running"
        events = client.get(f"/api/v1/goals/{goal['goal_id']}/events?limit=50")
        assert events.status_code == 200
        recovery_success = next(
            event for event in events.json()["events"]
            if event["event_type"] == "recovery.success"
        )
        assert recovery_success["execution_id"] == proposal["execution_id"]
        recoveries = client.get(f"/api/v1/goals/{goal['goal_id']}/recoveries")
        assert recoveries.status_code == 200, recoveries.text
        assert recoveries.json()["attempts"][0]["status"] == "SUCCESS"
        stop = client.post(
            f"/api/v1/projects/{project['project_id']}/services/{service['service_id']}/actions",
            json={"operation": "stop"},
        )
        assert stop.status_code == 200, stop.text
        assert stop.json()["state"] == "awaiting_approval"
        stop_approval = next(
            row for row in client.get("/approvals").json()
            if row["execution_id"] == stop.json()["execution_id"]
        )
        stop_action = stop_approval["actions"][0]
        stopped = client.post("/approvals", json={
            "action_id": stop_action["action_id"], "action_type": stop_action["action_type"],
            "execution_id": stop.json()["execution_id"], "status": "approved",
        })
        assert stopped.status_code == 200, stopped.text
        assert stopped.json()["execution"]["state"] == "success"
        process_stopped_observation = client.post(
            f"/api/v1/goals/{process_goal['goal_id']}/observe"
        )
        assert process_stopped_observation.status_code == 200, process_stopped_observation.text
        assert process_stopped_observation.json()["verdict"] == "VIOLATED"
        assert process_stopped_observation.json()["observed"]["process_state"] == "stopped"
        down = client.post(f"/api/v1/goals/{goal['goal_id']}/observe")
        assert down.status_code == 200, down.text
        assert down.json()["verdict"] == "VIOLATED"
        assert down.json()["observed"]["http_state"] == "UNREACHABLE"
        assert down.json()["observed"]["http_error"] == "connection_refused"
        service_events = client.get(f"/api/v1/goals/{goal['goal_id']}/events?limit=50").json()["events"]
        assert any(event["event_type"] == "service.control.awaiting_approval" for event in service_events)
        assert any(event["execution_id"] == stop.json()["execution_id"] for event in service_events)
        terminal = [
            event for event in service_events
            if event["execution_id"] == stop.json()["execution_id"]
            and event["event_type"] == "service.control.success"
        ]
        assert len(terminal) == 1
        client.get(f"/api/v1/goals/{goal['goal_id']}/events?limit=50")
        repeated = client.get(f"/api/v1/goals/{goal['goal_id']}/events?limit=50").json()["events"]
        assert sum(
            event["execution_id"] == stop.json()["execution_id"]
            and event["event_type"] == "service.control.success"
            for event in repeated
        ) == 1
        refused = client.post(
            f"/api/v1/projects/{project['project_id']}/services",
            json={"name": "bad-target", "command": "python3", "arguments": [],
                  "port": port, "health_path": "//example.com"},
        )
        assert refused.status_code == 422
        refused_exec = client.post(
            f"/api/v1/projects/{project['project_id']}/services",
            json={"name": "bad-exec", "command": "bash", "arguments": [], "port": port},
        )
        assert refused_exec.status_code == 422


def test_project_goal_schema_v4_preserves_existing_v2_records(tmp_path):
    path = tmp_path / "continuum.db"
    raw = sqlite3.connect(path)
    raw.execute("CREATE TABLE project_goal_schema (singleton INTEGER PRIMARY KEY, version INTEGER NOT NULL)")
    raw.execute("INSERT INTO project_goal_schema VALUES(1,2)")
    raw.execute("CREATE TABLE prior_data (value TEXT NOT NULL)")
    raw.execute("INSERT INTO prior_data VALUES('keep me')")
    raw.commit()
    raw.close()
    store = ProjectGoalStore(path)
    assert store.db.execute("SELECT version FROM project_goal_schema WHERE singleton=1").fetchone()[0] == 12
    assert store.db.execute("SELECT value FROM prior_data").fetchone()[0] == "keep me"
    assert store.db.execute("SELECT COUNT(*) FROM managed_services").fetchone()[0] == 0
    assert list(tmp_path.glob("continuum.db.pre-v6-2-*.bak"))
    store.close()


def test_v3_service_rows_gain_bounded_timeout_without_data_loss(tmp_path):
    path = tmp_path / "continuum.db"
    raw = sqlite3.connect(path)
    raw.executescript(
        "CREATE TABLE project_goal_schema (singleton INTEGER PRIMARY KEY, version INTEGER NOT NULL);"
        "INSERT INTO project_goal_schema VALUES(1,3);"
        "CREATE TABLE projects (project_id TEXT PRIMARY KEY, name TEXT NOT NULL, root TEXT NOT NULL UNIQUE, "
        "kind TEXT NOT NULL, kinds_json TEXT NOT NULL, scripts_json TEXT NOT NULL, owner_id TEXT NOT NULL, "
        "created_at TEXT NOT NULL, updated_at TEXT NOT NULL, archived_at TEXT);"
        "INSERT INTO projects VALUES('p','project','repo','git','[]','[]','owner','now','now',NULL);"
        "CREATE TABLE managed_services (service_id TEXT PRIMARY KEY, project_id TEXT NOT NULL, "
        "name TEXT NOT NULL, command TEXT NOT NULL, arguments_json TEXT NOT NULL, working_directory TEXT NOT NULL, "
        "port INTEGER NOT NULL, health_path TEXT NOT NULL, expected_status INTEGER NOT NULL, owner_id TEXT NOT NULL, "
        "created_at TEXT NOT NULL, updated_at TEXT NOT NULL);"
        "INSERT INTO managed_services VALUES('s','p','api','python3','[]','repo',9000,'/health',200,'owner','now','now');"
    )
    raw.commit()
    raw.close()
    store = ProjectGoalStore(path)
    service = store.get_service("s")
    assert service is not None
    assert service["timeout_ms"] == 1500
    assert service["port"] == 9000
    assert store.db.execute("SELECT version FROM project_goal_schema WHERE singleton=1").fetchone()[0] == 12
    assert list(tmp_path.glob("continuum.db.pre-v6-2-*.bak"))
    store.close()


def test_task_run_revision_authorization_reconciliation_is_idempotent(tmp_path):
    store = ProjectGoalStore(tmp_path / "tasks.db")
    project = store.register_project(name="tasks", root="", kind="folder", kinds=[], scripts=[], owner_id="operator")
    task = store.register_task(project_id=project["project_id"], name="tests", category="test",
        command="python3", arguments=["-m", "pytest"], working_directory=".", timeout_seconds=30,
        output_limit=8192, expected_exit_code=0, artifact_path="dist/result.txt", expected_sha256="a" * 64)
    assert task["expected_sha256"] == "a" * 64
    run = store.record_task_run(task_id=task["task_id"], project_id=project["project_id"],
        execution_id="execution-1", state="awaiting_approval", exit_code=None, stdout="", stderr="",
        output_digest="", truncated=False, verification="PENDING", started_at="start", finished_at=None,
        task_revision=task["revision"], actor_id="operator", authorization="AWAITING_APPROVAL",
        output_status="NO_OUTPUT_OR_UNAVAILABLE")
    assert run["task_revision"] == 1
    assert run["authorization"] == "AWAITING_APPROVAL"
    assert store.update_task_run("execution-1", state="succeeded", exit_code=0, finished_at="finish",
        error="", authorization="AUTHORIZED", verification="VERIFIED",
        verification_detail={"expected_exit_code": 0, "observed_exit_code": 0})["state"] == "succeeded"
    again = store.update_task_run("execution-1", state="succeeded", exit_code=0, finished_at="finish",
        error="", authorization="AUTHORIZED", verification="VERIFIED",
        verification_detail={"expected_exit_code": 0, "observed_exit_code": 0})
    assert again["run_id"] == run["run_id"]
    assert len(store.list_task_runs(project["project_id"])) == 1
    assert "stdout" not in store.list_task_runs(project["project_id"])[0]
    store.close()


def test_task_edits_are_compare_and_swap_immutable_and_run_revision_scoped(tmp_path):
    store = ProjectGoalStore(tmp_path / "revision.db")
    project = store.register_project(name="revision", root="", kind="folder", kinds=[], scripts=[], owner_id="operator")
    task = store.register_task(project_id=project["project_id"], name="tests", category="test",
        command="python3", arguments=["old.py"], working_directory=".", timeout_seconds=30,
        output_limit=4096, expected_exit_code=0, actor_id="operator")
    definition = {key:task[key] for key in (
        "name", "category", "command", "arguments", "working_directory", "timeout_seconds",
        "output_limit", "expected_exit_code", "artifact_path", "expected_sha256", "service_id",
    )}
    definition["arguments"] = ["new.py"]
    edited = store.update_task(task["task_id"], expected_revision=1, definition=definition, actor_id="operator")
    assert edited is not None and edited["revision"] == 2
    assert store.get_task_revision(task["task_id"], 1)["definition"]["arguments"] == ["old.py"]
    assert store.get_task_revision(task["task_id"], 2)["definition"]["arguments"] == ["new.py"]
    assert store.update_task(task["task_id"], expected_revision=1, definition=definition, actor_id="operator") is None
    with sqlite3.connect(store.path) as raw, pytest.raises(sqlite3.IntegrityError, match="immutable"):
        raw.execute("UPDATE project_task_revisions SET actor_id='forged' WHERE task_id=? AND revision=1", (task["task_id"],))
    run = store.record_task_run(task_id=task["task_id"], project_id=project["project_id"],
        execution_id="revision-execution", state="awaiting_approval", exit_code=None, stdout="", stderr="",
        output_digest="", truncated=False, verification="PENDING", started_at="start", finished_at=None,
        task_revision=1, actor_id="operator", authorization="AWAITING_APPROVAL")
    assert run["task_revision"] == 1
    assert store.get_task_revision(run["task_id"], run["task_revision"])["definition"]["arguments"] == ["old.py"]
    assert store.set_task_enabled(task["task_id"], enabled=False, expected_revision=2, actor_id="operator")["revision"] == 3
    assert store.set_task_enabled(task["task_id"], enabled=True, expected_revision=2, actor_id="operator") is None
    assert store.set_task_enabled(task["task_id"], enabled=True, expected_revision=3, actor_id="operator")["revision"] == 4
    assert [row["revision"] for row in store.list_task_revisions(task["task_id"])] == [4, 3, 2, 1]
    store.close()


def test_registered_task_uses_exact_action_approval_and_transient_output(tmp_path, monkeypatch):
    monkeypatch.setenv("ACTIONMESH_AGENT", "1")
    monkeypatch.setenv("ACTIONMESH_WORKSPACE_ROOT", str(tmp_path))
    monkeypatch.setenv("ACTIONMESH_AUDIT_DB", str(tmp_path / "audit.db"))
    monkeypatch.setenv("ACTIONMESH_ALLOW_SHELL", "1")
    monkeypatch.delenv("ACTIONMESH_ALLOWED_COMMANDS", raising=False)
    monkeypatch.delenv("ACTIONMESH_DENIED_COMMANDS", raising=False)
    repo = tmp_path / "task-repo"
    repo.mkdir()
    script = repo / "task.py"
    script.write_text("import pathlib, sys\npathlib.Path('artifact.txt').write_text('artifact\\n')\nprint('task stdout')\nprint('task stderr', file=sys.stderr)\n", encoding="utf-8")

    with TestClient(create_app(), client=("127.0.0.1", 12345)) as client:
        project = client.post("/api/v1/projects", json={"path": "task-repo"}).json()
        created = client.post(f"/api/v1/projects/{project['project_id']}/tasks", json={
            "name": "finite-check", "category": "test", "command": "python3",
            "arguments": ["task.py"], "working_directory": ".", "timeout_seconds": 30,
            "artifact_path":"artifact.txt", "expected_sha256":hashlib.sha256(b"artifact\n").hexdigest(),
        })
        assert created.status_code == 200, created.text
        task = created.json()
        assert task["revision"] == 1
        client.post("/consents", json={"actor_id":"voiceos-local", "scope":"system.shell", "max_risk":"critical"}).raise_for_status()
        client.post("/consents", json={"actor_id":"voiceos-local", "scope":"file.read", "max_risk":"medium"}).raise_for_status()
        requested = client.post(f"/api/v1/projects/{project['project_id']}/tasks/{task['task_id']}/run", json={})
        assert requested.status_code == 200, requested.text
        result = requested.json()
        assert result["state"] == "awaiting_approval", result
        edited = client.put(f"/api/v1/projects/{project['project_id']}/tasks/{task['task_id']}", json={
            "revision":task["revision"], "arguments":["changed.py"],
        })
        assert edited.status_code == 200, edited.text
        assert edited.json()["revision"] == task["revision"] + 1
        stale = client.put(f"/api/v1/projects/{project['project_id']}/tasks/{task['task_id']}", json={
            "revision":task["revision"], "arguments":["forbidden.py"],
        })
        assert stale.status_code == 409
        revisions = client.get(f"/api/v1/projects/{project['project_id']}/tasks/{task['task_id']}/revisions").json()["revisions"]
        assert revisions[0]["definition"]["arguments"] == ["changed.py"]
        assert revisions[1]["definition"]["arguments"] == ["task.py"]
        approval = next(row for row in client.get("/approvals").json() if row["execution_id"] == result["execution_id"])
        action = approval["actions"][0]
        approved = client.post("/approvals", json={"action_id":action["action_id"],
            "action_type":action["action_type"], "execution_id":result["execution_id"], "status":"approved"})
        assert approved.status_code == 200, approved.text
        runs = client.get(f"/api/v1/projects/{project['project_id']}/task-runs").json()["runs"]
        assert len(runs) == 1
        assert runs[0]["state"] == "succeeded"
        assert runs[0]["exit_code"] == 0
        assert runs[0]["verification"] == "UNVERIFIED"
        assert runs[0]["task_revision"] == 1
        assert runs[0]["execution_id"] == result["execution_id"]
        assert runs[0]["output_status"] == "AVAILABLE_TRANSIENT"
        assert runs[0]["verification_detail"]["output_bytes"] > 0
        audit_before_output = client.get("/audit").json()
        output = client.get(f"/api/v1/projects/{project['project_id']}/task-runs/{result['run_id']}/output")
        assert output.status_code == 200, output.text
        assert output.json()["status"] == "AVAILABLE_TRANSIENT"
        assert output.json()["stdout"] == "task stdout\n"
        assert output.json()["stderr"] == "task stderr\n"
        assert client.get("/audit").json() == audit_before_output
        receipt_before_verify = client.get(f"/executions/{result['execution_id']}").json()
        verified = client.post(f"/api/v1/projects/{project['project_id']}/task-runs/{result['run_id']}/verify", json={})
        assert verified.status_code == 200, verified.text
        assert verified.json()["verdict"] == "VERIFIED"
        assert verified.json()["evidence"]["observed_sha256"] == hashlib.sha256(b"artifact\n").hexdigest()
        proof_evidence = verified.json()["proof_evidence"]
        assert proof_evidence["observed"]["checks"] == {"exit_code": True, "artifact": True}
        assert client.get(f"/executions/{result['execution_id']}").json() == receipt_before_verify
        script_artifact = repo / "artifact.txt"
        script_artifact.write_text("changed after verification\n", encoding="utf-8")
        contradicted = client.post(
            f"/api/v1/projects/{project['project_id']}/task-runs/{result['run_id']}/verify", json={},
        )
        assert contradicted.status_code == 200
        assert contradicted.json()["verdict"] == "CONTRADICTED"
        assert contradicted.json()["evidence"]["expected_sha256"] != contradicted.json()["evidence"]["observed_sha256"]
        proof_history = client.get(
            f"/api/v1/projects/{project['project_id']}/task-runs/{result['run_id']}/evidence",
        ).json()["evidence"]
        assert [row["verdict"] for row in proof_history] == ["CONTRADICTED", "VERIFIED"]
        filtered_history = client.get(
            f"/api/v1/projects/{project['project_id']}/task-runs/{result['run_id']}/evidence",
            params={"verdict": "VERIFIED", "limit": 1},
        )
        assert filtered_history.status_code == 200
        assert [row["verdict"] for row in filtered_history.json()["evidence"]] == ["VERIFIED"]
        assert client.get(
            f"/api/v1/projects/{project['project_id']}/task-runs/{result['run_id']}/evidence",
            params={"verdict": "HEALTHY"},
        ).status_code == 422

        failing_script = repo / "fail.py"
        failing_script.write_text("import sys\nprint('intentional failure')\nsys.exit(7)\n", encoding="utf-8")
        failing_task = client.post(f"/api/v1/projects/{project['project_id']}/tasks", json={
            "name":"failing-check", "category":"test", "command":"python3",
            "arguments":["fail.py"], "working_directory":".", "timeout_seconds":30,
        }).json()
        failed_request = client.post(f"/api/v1/projects/{project['project_id']}/tasks/{failing_task['task_id']}/run", json={}).json()
        failed_pending = next(row for row in client.get("/approvals").json() if row["execution_id"] == failed_request["execution_id"])
        failed_action = failed_pending["actions"][0]
        client.post("/approvals", json={"action_id":failed_action["action_id"],
            "action_type":failed_action["action_type"], "execution_id":failed_request["execution_id"], "status":"approved"}).raise_for_status()
        failed_run = next(row for row in client.get(f"/api/v1/projects/{project['project_id']}/task-runs").json()["runs"]
                          if row["task_id"] == failing_task["task_id"])
        assert failed_run["state"] == "succeeded"  # ActionMesh observed a completed process.
        assert failed_run["exit_code"] == 7
        assert failed_run["verification"] == "FAILED"  # The registered expected exit code was 0.


def test_registered_task_verifies_registered_service_health(tmp_path, monkeypatch):
    monkeypatch.setenv("ACTIONMESH_AGENT", "1")
    monkeypatch.setenv("ACTIONMESH_WORKSPACE_ROOT", str(tmp_path))
    monkeypatch.setenv("ACTIONMESH_AUDIT_DB", str(tmp_path / "audit.db"))
    monkeypatch.setenv("ACTIONMESH_ALLOW_SHELL", "1")
    monkeypatch.delenv("ACTIONMESH_ALLOWED_COMMANDS", raising=False)
    monkeypatch.delenv("ACTIONMESH_DENIED_COMMANDS", raising=False)
    repo = tmp_path / "service-project"
    repo.mkdir()
    (repo / "index.html").write_text("healthy\n", encoding="utf-8")
    script = repo / "check.py"
    script.write_text("print('check complete')\n", encoding="utf-8")
    with socket.socket() as probe:
        probe.bind(("127.0.0.1", 0))
        port = probe.getsockname()[1]
    server = subprocess.Popen([sys.executable, "-m", "http.server", str(port), "--bind", "127.0.0.1"],
        cwd=repo, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    try:
        ready = False
        for _ in range(50):
            try:
                with urlopen(f"http://127.0.0.1:{port}/", timeout=0.2) as response:
                    ready = response.status == 200
                    break
            except OSError:
                time.sleep(0.05)
        assert ready, "disposable loopback service did not become ready"
        with TestClient(create_app(), client=("127.0.0.1", 12345)) as client:
            project = client.post("/api/v1/projects", json={"path":"service-project"}).json()
            registered = client.post(f"/api/v1/projects/{project['project_id']}/services", json={
                "name":"task-health", "command":"python3", "arguments":[], "working_directory":".",
                "port":port, "health_path":"/", "expected_status":200,
            })
            assert registered.status_code == 200, registered.text
            service = registered.json()
            task_response = client.post(f"/api/v1/projects/{project['project_id']}/tasks", json={
                "name":"check-and-health", "category":"test", "command":"python3",
                "arguments":["check.py"], "working_directory":".", "service_id":service["service_id"],
            })
            assert task_response.status_code == 200, task_response.text
            task = task_response.json()
            client.post("/consents", json={"actor_id":"voiceos-local", "scope":"system.shell", "max_risk":"critical"}).raise_for_status()
            client.post("/consents", json={"actor_id":"voiceos-local", "scope":"device.server.read", "max_risk":"low"}).raise_for_status()
            requested = client.post(f"/api/v1/projects/{project['project_id']}/tasks/{task['task_id']}/run", json={}).json()
            assert requested["state"] == "awaiting_approval"
            pending = next(row for row in client.get("/approvals").json() if row["execution_id"] == requested["execution_id"])
            action = pending["actions"][0]
            approved = client.post("/approvals", json={"action_id":action["action_id"],
                "action_type":action["action_type"], "execution_id":requested["execution_id"], "status":"approved"})
            assert approved.status_code == 200, approved.text
            run = client.get(f"/api/v1/projects/{project['project_id']}/task-runs").json()["runs"][0]
            result = client.post(f"/api/v1/projects/{project['project_id']}/task-runs/{run['run_id']}/verify", json={})
            assert result.status_code == 200, result.text
            assert result.json()["verdict"] == "INSUFFICIENT_EVIDENCE"
            assert result.json()["evidence"]["service_observed_status"] == 200
            assert result.json()["evidence"]["service_health"] is True
            assert result.json()["evidence"]["service_process_state"] == "unknown"
            assert result.json()["evidence"]["checks"]["process_running"] is None
            assert result.json()["proof_evidence"]["provenance"]["sources"][-1]["shares_adapter"]
            server.terminate()
            server.wait(timeout=5)
            failed_health = client.post(
                f"/api/v1/projects/{project['project_id']}/task-runs/{run['run_id']}/verify", json={},
            )
            assert failed_health.status_code == 200, failed_health.text
            assert failed_health.json()["verdict"] == "CONTRADICTED"
            assert failed_health.json()["evidence"]["service_health"] is False
    finally:
        if server.poll() is None:
            server.terminate()
            server.wait(timeout=5)


def test_voice_project_command_is_selected_project_scoped_and_durable(tmp_path, monkeypatch):
    monkeypatch.setenv("ACTIONMESH_AGENT", "1")
    monkeypatch.setenv("ACTIONMESH_WORKSPACE_ROOT", str(tmp_path))
    monkeypatch.setenv("ACTIONMESH_AUDIT_DB", str(tmp_path / "audit.db"))
    monkeypatch.setenv("ACTIONMESH_ALLOW_SHELL", "1")
    monkeypatch.delenv("ACTIONMESH_ALLOWED_COMMANDS", raising=False)
    monkeypatch.delenv("ACTIONMESH_DENIED_COMMANDS", raising=False)
    project_a = tmp_path / "project-a"
    project_b = tmp_path / "project-b"
    project_a.mkdir()
    project_b.mkdir()
    (project_a / "check.py").write_text("print('project-a verified')\n", encoding="utf-8")
    (project_b / "test_b.py").write_text("print('project-b only')\n", encoding="utf-8")

    with TestClient(create_app(), client=("127.0.0.1", 12345)) as client:
        project_a_record = client.post("/api/v1/projects", json={"path":"project-a"}).json()
        project_b_record = client.post("/api/v1/projects", json={"path":"project-b"}).json()
        task_a = client.post(f"/api/v1/projects/{project_a_record['project_id']}/tasks", json={
            "name":"Configured tests", "category":"test", "command":"python3",
            "arguments":["check.py"], "working_directory":".", "timeout_seconds":30,
        }).json()
        task_b = client.post(f"/api/v1/projects/{project_b_record['project_id']}/tasks", json={
            "name":"B tests", "category":"test", "command":"python3",
            "arguments":["test_b.py"], "working_directory":".", "timeout_seconds":30,
        }).json()

        assert client.post(f"/api/v1/projects/{project_a_record['project_id']}/select").status_code == 200
        preview_a = client.post("/voiceos/project-command", json={"text":"Run my configured tests"})
        assert preview_a.status_code == 200, preview_a.text
        preview = preview_a.json()
        assert preview["state"] == "PREVIEW"
        assert preview["project_id"] == project_a_record["project_id"]
        assert preview["task_id"] == task_a["task_id"]
        assert preview["immutable_revision_available"] is True

        assert client.post(f"/api/v1/projects/{project_b_record['project_id']}/select").status_code == 200
        wrong_project = client.post("/voiceos/project-command", json={
            "text":"Run my configured tests", "confirm":True,
            "task_id":task_a["task_id"], "task_revision":task_a["revision"],
            "idempotency_key":"v65-project-b-must-not-run-a",
        })
        assert wrong_project.status_code == 404
        preview_b = client.post("/voiceos/project-command", json={"text":"Run my configured tests"}).json()
        assert preview_b["project_id"] == project_b_record["project_id"]
        assert preview_b["task_id"] == task_b["task_id"]

        assert client.post(f"/api/v1/projects/{project_a_record['project_id']}/select").status_code == 200
        client.post("/consents", json={"actor_id":"voiceos-local", "scope":"system.shell", "max_risk":"critical"}).raise_for_status()
        body = {
            "text":"Run my configured tests", "confirm":True,
            "task_id":task_a["task_id"], "task_revision":task_a["revision"],
            "idempotency_key":"v65-project-a-tests-000001",
        }
        submitted = client.post("/voiceos/project-command", json=body)
        assert submitted.status_code == 200, submitted.text
        result = submitted.json()
        workflow = result["workflow"]
        task_result = result["task_result"]
        assert workflow["state"] == "AWAITING_APPROVAL"
        assert workflow["project_id"] == project_a_record["project_id"]
        assert workflow["task_revision"] == task_a["revision"]
        assert task_result["state"] == "awaiting_approval"
        replay = client.post("/voiceos/project-command", json=body)
        assert replay.status_code == 200 and replay.json()["replayed"] is True
        assert replay.json()["workflow"]["workflow_id"] == workflow["workflow_id"]
        assert len(client.get(f"/api/v1/projects/{project_a_record['project_id']}/task-runs").json()["runs"]) == 1

        approval = next(row for row in client.get("/approvals").json() if row["execution_id"] == task_result["execution_id"])
        action = approval["actions"][0]
        client.post("/approvals", json={"action_id":action["action_id"], "action_type":action["action_type"],
            "execution_id":task_result["execution_id"], "status":"approved"}).raise_for_status()
        run = client.get(f"/api/v1/projects/{project_a_record['project_id']}/task-runs").json()["runs"][0]
        assert run["exit_code"] == 0 and run["task_id"] == task_a["task_id"]
        output = client.get(f"/api/v1/projects/{project_a_record['project_id']}/task-runs/{run['run_id']}/output").json()
        assert output["stdout"] == "project-a verified\n"
        verification = client.post(f"/api/v1/projects/{project_a_record['project_id']}/task-runs/{run['run_id']}/verify", json={})
        assert verification.status_code == 200 and verification.json()["verdict"] == "VERIFIED"
        proof = verification.json()["proof_evidence"]
        assert proof["project_id"] == project_a_record["project_id"]
        assert proof["task_id"] == task_a["task_id"] and proof["run_id"] == run["run_id"]
        assert proof["execution_id"] == task_result["execution_id"]
        assert proof["observer_type"] == "project-task-verifier"
        assert proof["verdict"] == "VERIFIED" and proof["provenance"]["raw_content_stored"] is False
        evidence_page = client.get(
            f"/api/v1/projects/{project_a_record['project_id']}/task-runs/{run['run_id']}/evidence",
        )
        assert evidence_page.status_code == 200
        assert evidence_page.json()["evidence"][0]["evidence_id"] == proof["evidence_id"]
        completed = client.get(f"/voiceos/project-workflows/{workflow['workflow_id']}").json()["workflow"]
        assert completed["state"] == "COMPLETED"
        assert completed["execution_id"] == task_result["execution_id"]
        assert [event["state"] for event in completed["events"]] == ["READY", "AWAITING_APPROVAL", "COMPLETED"]
        workflow_page = client.get(f"/api/v1/projects/{project_a_record['project_id']}/workflows?limit=10&offset=0").json()
        assert workflow_page["workflows"][0]["workflow_id"] == workflow["workflow_id"]

    reopened = ProjectGoalStore(tmp_path / "continuum.db")
    persisted = reopened.get_project_workflow(workflow["workflow_id"])
    assert persisted is not None
    assert persisted["project_id"] == project_a_record["project_id"]
    assert persisted["task_id"] == task_a["task_id"]
    assert persisted["execution_id"] == task_result["execution_id"]
    assert [event["state"] for event in persisted["events"]] == ["READY", "AWAITING_APPROVAL", "COMPLETED"]
    evidence = reopened.list_verification_evidence(project_a_record["project_id"], run_id=run["run_id"])
    assert evidence[0]["evidence_id"] == proof["evidence_id"]
    assert evidence[0]["observed"]["checks"]["exit_code"] is True
    with sqlite3.connect(reopened.path) as raw, pytest.raises(sqlite3.IntegrityError, match="immutable"):
        raw.execute("UPDATE project_verification_evidence SET verdict='VERIFIED' WHERE evidence_id=?", (proof["evidence_id"],))
    assert reopened.selected_project()["project_id"] == project_a_record["project_id"]


def test_parallelworld_preview_metadata_and_events_survive_restart_without_content(tmp_path):
    path = tmp_path / "continuum.db"
    store = ProjectGoalStore(path)
    project = store.register_project(name="pw", root="repo", kind="folder", kinds=[], scripts=[], owner_id="operator")
    preview = store.create_parallelworld_preview(
        preview_id="preview-1", project_id=project["project_id"], actor_id="operator",
        workspace_identity="workspace-sha256", created_at="2026-11-11T00:00:00+00:00",
        expires_at="2026-11-11T01:00:00+00:00", summary={"operations":1},
        source_hashes={"repo/file.txt":"a"*64}, target_paths=["repo/file.txt"],
        operation_status=[{"index":0,"op":"edit","state":"PREVIEWED"}], correlation_id="corr-1",
    )
    assert preview["events"][0]["state"] == "PREVIEWED"
    assert "content" not in preview and "find" not in str(preview)
    store.update_parallelworld_preview(
        "preview-1", review_state="AWAITING_APPROVAL", execution_id="exec-1",
        operation_status=[{"index":0,"op":"edit","state":"AWAITING_APPROVAL"}],
        verification={}, errors=[], final_outcome="AWAITING_APPROVAL",
        occurred_at="2026-11-11T00:01:00+00:00", approval_reference="exec:exec-1",
    )
    store.close()
    reopened = ProjectGoalStore(path)
    restored = reopened.get_parallelworld_preview("preview-1")
    assert restored is not None and restored["project_id"] == project["project_id"]
    assert restored["execution_id"] == "exec-1"
    assert [event["state"] for event in restored["events"]] == ["PREVIEWED","AWAITING_APPROVAL"]
    assert reopened.list_parallelworld_previews(project_id=project["project_id"],actor_id="operator")[0]["preview_id"] == "preview-1"
    with sqlite3.connect(path) as raw, pytest.raises(sqlite3.IntegrityError, match="append-only"):
        raw.execute("UPDATE parallelworld_preview_events SET detail='forged' WHERE preview_id='preview-1'")
    reopened.close()


def test_versioned_api_registers_project_creates_and_observes_independent_goal(tmp_path, monkeypatch):
    monkeypatch.setenv("ACTIONMESH_AGENT", "1")
    monkeypatch.setenv("ACTIONMESH_WORKSPACE_ROOT", str(tmp_path))
    monkeypatch.setenv("ACTIONMESH_AUDIT_DB", str(tmp_path / "audit.db"))
    monkeypatch.setenv("ACTIONMESH_ALLOW_SHELL", "1")
    monkeypatch.delenv("ACTIONMESH_ALLOWED_COMMANDS", raising=False)
    monkeypatch.delenv("ACTIONMESH_DENIED_COMMANDS", raising=False)
    project_dir = tmp_path / "sample-repo"
    project_dir.mkdir()
    subprocess.run(["git", "init", str(project_dir)], check=True, capture_output=True)
    (project_dir / "pyproject.toml").write_text("[project]\nname='sample'\n", encoding="utf-8")
    (project_dir / "present.txt").write_text("actual file\n", encoding="utf-8")
    subprocess.run(
        ["git", "-C", str(project_dir), "-c", "user.name=Test", "-c", "user.email=test@example.invalid",
         "add", "pyproject.toml", "present.txt"], check=True, capture_output=True,
    )
    subprocess.run(
        ["git", "-C", str(project_dir), "-c", "user.name=Test", "-c", "user.email=test@example.invalid",
         "commit", "-m", "initial"], check=True, capture_output=True,
    )
    with TestClient(create_app(), client=("127.0.0.1", 12345)) as client:
        root_registration = client.post("/api/v1/projects", json={"path": "."})
        assert root_registration.status_code == 200, root_registration.text
        assert root_registration.json()["root"] == ""
        assert client.post("/consents", json={
            "actor_id": "voiceos-local", "scope": "device.project.read", "max_risk": "low",
        }).status_code == 200
        root_status = client.get(
            f"/api/v1/projects/{root_registration.json()['project_id']}/status"
        )
        assert root_status.status_code == 200, root_status.text
        assert root_status.json()["verified"] is True
        registration = client.post("/api/v1/projects", json={"path": "sample-repo"})
        assert registration.status_code == 200, registration.text
        project = registration.json()
        assert project["kinds"] == ["git", "python"]
        assert project["location"] == str(project_dir)
        selected = client.post(f"/api/v1/projects/{project['project_id']}/select")
        assert selected.status_code == 200
        second_project = client.get("/api/v1/projects").json()
        assert second_project["selected"]["project_id"] == project["project_id"]
        assert client.post("/consents", json={
            "actor_id": "voiceos-local", "scope": "device.project.read", "max_risk": "low",
        }).status_code == 200
        status = client.get(f"/api/v1/projects/{project['project_id']}/status")
        assert status.status_code == 200, status.text
        assert status.json()["verified"] is True
        assert status.json()["status"].get("branch") in {"main", "master"}, status.json()
        assert status.json()["status"]["changed"] == 0
        created = client.post("/api/v1/goals", json={
            "contract_type": "file_exists", "resource": "present.txt", "expected": True,
            "description": "Required file exists", "interval_seconds": 3,
        })
        assert created.status_code == 200, created.text
        goal = created.json()
        assert goal["project_id"] == project["project_id"]
        assert goal["observer"] == "workspace.file.exists"
        assert client.post("/consents", json={
            "actor_id": "voiceos-local", "scope": "device.file.list", "max_risk": "low",
        }).status_code == 200
        denied_baseline = client.post(
            f"/api/v1/projects/{project['project_id']}/files/hash",
            json={"path": "present.txt"},
        )
        assert denied_baseline.status_code == 409
        assert client.post("/consents", json={
            "actor_id": "voiceos-local", "scope": "file.read", "max_risk": "medium",
        }).status_code == 200
        baseline = client.post(
            f"/api/v1/projects/{project['project_id']}/files/hash",
            json={"path": "present.txt"},
        )
        assert baseline.status_code == 200, baseline.text
        assert baseline.json()["verified"] is True
        assert len(baseline.json()["sha256"]) == 64
        hash_goal_response = client.post("/api/v1/goals", json={
            "project_id": project["project_id"], "contract_type": "file_sha256",
            "resource": "present.txt", "expected": baseline.json()["sha256"],
            "baseline_execution_id": baseline.json()["execution_id"],
            "interval_seconds": 10,
        })
        assert hash_goal_response.status_code == 200, hash_goal_response.text
        hash_goal = hash_goal_response.json()
        assert hash_goal["expected"]["sha256"] == baseline.json()["sha256"]
        created_hash_event = client.get(
            f"/api/v1/goals/{hash_goal['goal_id']}/events?limit=10"
        ).json()["events"][-1]
        assert created_hash_event["execution_id"] == baseline.json()["execution_id"]
        hash_observation = client.post(f"/api/v1/goals/{hash_goal['goal_id']}/observe")
        assert hash_observation.status_code == 200, hash_observation.text
        assert hash_observation.json()["verdict"] == "VERIFIED"
        (project_dir / "present.txt").write_text("changed after baseline\n", encoding="utf-8")
        changed_observation = client.post(f"/api/v1/goals/{hash_goal['goal_id']}/observe")
        assert changed_observation.status_code == 200, changed_observation.text
        assert changed_observation.json()["verdict"] == "VIOLATED"
        assert changed_observation.json()["observed"]["sha256"] != baseline.json()["sha256"]
        observed = client.post(f"/api/v1/goals/{goal['goal_id']}/observe")
        assert observed.status_code == 200, observed.text
        assert observed.json()["verdict"] == "VERIFIED"
        absent_goal = client.post("/api/v1/goals", json={
            "contract_type": "file_exists", "resource": "missing.txt", "expected": True,
        })
        assert absent_goal.status_code == 200, absent_goal.text
        absent_observation = client.post(
            f"/api/v1/goals/{absent_goal.json()['goal_id']}/observe"
        )
        assert absent_observation.status_code == 200, absent_observation.text
        assert absent_observation.json()["verdict"] == "VIOLATED"
        events = client.get(f"/api/v1/goals/{goal['goal_id']}/events?limit=10")
        assert events.status_code == 200
        assert [entry["event_type"] for entry in events.json()["events"]][:2] == [
            "goal.observed", "goal.created",
        ]
        monitor_on = client.post(f"/api/v1/goals/{goal['goal_id']}/monitor", json={"enabled": True})
        assert monitor_on.status_code == 200
        deadline = time.monotonic() + 7
        while time.monotonic() < deadline:
            observations = client.get(f"/api/v1/goals/{goal['goal_id']}/evidence?limit=10").json()
            if observations["count"] >= 2:
                break
            time.sleep(0.2)
        assert observations["count"] >= 2, "opt-in monitor did not create a real second observation"
        assert client.post(f"/api/v1/goals/{goal['goal_id']}/monitor", json={"enabled": False}).status_code == 200
        # A client cannot smuggle authority into a stored contract.
        refused = client.post("/api/v1/goals", json={
            "project_id": project["project_id"], "contract_type": "file_exists",
            "resource": "present.txt", "grants": [],
        })
        assert refused.status_code == 400

    with TestClient(create_app(), client=("127.0.0.1", 12345)) as reopened:
        restored = reopened.get(f"/api/v1/goals/{goal['goal_id']}")
        assert restored.status_code == 200
        assert restored.json()["current_observation"] == "VERIFIED"
        assert reopened.get(f"/api/v1/goals/{goal['goal_id']}/events?limit=50").json()["count"] >= 5
