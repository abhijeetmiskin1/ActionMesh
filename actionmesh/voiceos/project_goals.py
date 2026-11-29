"""Durable, independent project registrations and Goal Contracts.

This store owns goal configuration and its append-only observation history. It does
not authorize or execute repairs; observations are dispatched by the existing
VoiceOS/ActionMesh orchestrator and linked here by execution id.
"""

from __future__ import annotations

import hashlib
import json
import sqlite3
import uuid
from datetime import UTC, datetime
from pathlib import Path
from typing import Any


def _now() -> str:
    return datetime.now(UTC).isoformat()


def _edge_key(ref: dict[str, Any]) -> str:
    """The ``kind:identity`` key a resource reference is addressed by."""
    return f"{ref.get('kind') or ''}:{ref.get('identity') or ''}"


class ProjectGoalStore:
    """SQLite persistence with additive, backup-first schema installation."""

    def __init__(self, database: str | Path) -> None:
        self.path = str(database)
        self._database_preexisted = self.path != ":memory:" and Path(self.path).is_file()
        self.db = sqlite3.connect(self.path, check_same_thread=False)
        self.db.row_factory = sqlite3.Row
        self.db.execute("PRAGMA foreign_keys=ON")
        self._migrate()

    def _migrate(self) -> None:
        schema_row = self.db.execute(
            "SELECT name FROM sqlite_master WHERE type='table' AND name='project_goal_schema'"
        ).fetchone()
        schema_version = 0
        if schema_row:
            version_row = self.db.execute(
                "SELECT version FROM project_goal_schema WHERE singleton=1"
            ).fetchone()
            schema_version = int(version_row[0]) if version_row else 0
            if schema_version > 13:
                raise sqlite3.DatabaseError("project goal schema is newer than this ActionMesh build")
        if schema_version < 8 and self._database_preexisted:
            backup = Path(f"{self.path}.pre-v6-2-{datetime.now(UTC).strftime('%Y%m%dT%H%M%S%fZ')}.bak")
            target = sqlite3.connect(str(backup))
            try:
                self.db.backup(target)
            finally:
                target.close()
            backup.chmod(0o600)
        with self.db:
            self.db.executescript(
                "CREATE TABLE IF NOT EXISTS project_goal_schema ("
                "singleton INTEGER PRIMARY KEY CHECK(singleton=1), version INTEGER NOT NULL);"
                "INSERT OR IGNORE INTO project_goal_schema(singleton,version) VALUES(1,3);"
                "CREATE TABLE IF NOT EXISTS projects ("
                "project_id TEXT PRIMARY KEY, name TEXT NOT NULL, root TEXT NOT NULL UNIQUE, "
                "kind TEXT NOT NULL DEFAULT 'unknown', kinds_json TEXT NOT NULL DEFAULT '[]', "
                "scripts_json TEXT NOT NULL DEFAULT '[]', owner_id TEXT NOT NULL, "
                "created_at TEXT NOT NULL, updated_at TEXT NOT NULL, archived_at TEXT);"
                "CREATE TABLE IF NOT EXISTS project_selection ("
                "selection_id INTEGER PRIMARY KEY CHECK(selection_id=1), "
                "project_id TEXT NOT NULL REFERENCES projects(project_id), selected_at TEXT NOT NULL);"
                "CREATE TABLE IF NOT EXISTS goal_contracts ("
                "goal_id TEXT PRIMARY KEY, project_id TEXT NOT NULL REFERENCES projects(project_id), "
                "owner_id TEXT NOT NULL, device_id TEXT NOT NULL, description TEXT NOT NULL, "
                "resource_identity TEXT NOT NULL, "
                "contract_type TEXT NOT NULL, expected_json TEXT NOT NULL, observer TEXT NOT NULL, "
                "interval_seconds INTEGER NOT NULL, recovery_json TEXT NOT NULL, "
                "attempt_budget INTEGER NOT NULL, attempts INTEGER NOT NULL DEFAULT 0, "
                "monitoring_enabled INTEGER NOT NULL DEFAULT 0, "
                "state TEXT NOT NULL, current_observation TEXT NOT NULL DEFAULT 'UNKNOWN', "
                "last_observed_at TEXT, created_at TEXT NOT NULL, updated_at TEXT NOT NULL, "
                "archived_at TEXT);"
                "CREATE INDEX IF NOT EXISTS goal_contracts_project "
                "ON goal_contracts(project_id, archived_at, created_at);"
                "CREATE TABLE IF NOT EXISTS goal_events ("
                "event_id INTEGER PRIMARY KEY AUTOINCREMENT, goal_id TEXT NOT NULL "
                "REFERENCES goal_contracts(goal_id), event_type TEXT NOT NULL, "
                "occurred_at TEXT NOT NULL, detail TEXT NOT NULL, correlation_id TEXT NOT NULL DEFAULT '', "
                "execution_id TEXT NOT NULL DEFAULT '', evidence_json TEXT NOT NULL DEFAULT '{}');"
                "CREATE INDEX IF NOT EXISTS goal_events_goal_time "
                "ON goal_events(goal_id, occurred_at DESC, event_id DESC);"
                "CREATE TRIGGER IF NOT EXISTS goal_events_no_update BEFORE UPDATE ON goal_events "
                "BEGIN SELECT RAISE(ABORT,'goal history is append-only'); END;"
                "CREATE TRIGGER IF NOT EXISTS goal_events_no_delete BEFORE DELETE ON goal_events "
                "BEGIN SELECT RAISE(ABORT,'goal history is append-only'); END;"
                "CREATE TABLE IF NOT EXISTS goal_observations ("
                "observation_id TEXT PRIMARY KEY, goal_id TEXT NOT NULL REFERENCES goal_contracts(goal_id), "
                "observer TEXT NOT NULL, target_identity TEXT NOT NULL, observed_at TEXT NOT NULL, "
                "fresh_until TEXT NOT NULL, expected_json TEXT NOT NULL, observed_json TEXT NOT NULL, "
                "verdict TEXT NOT NULL, evidence_digest TEXT NOT NULL DEFAULT '', "
                "execution_id TEXT NOT NULL DEFAULT '');"
                "CREATE INDEX IF NOT EXISTS goal_observations_goal_time "
                "ON goal_observations(goal_id, observed_at DESC);"
                "CREATE TABLE IF NOT EXISTS goal_execution_links ("
                "goal_id TEXT NOT NULL REFERENCES goal_contracts(goal_id), "
                "execution_id TEXT NOT NULL, relation TEXT NOT NULL, created_at TEXT NOT NULL, "
                "PRIMARY KEY(goal_id, execution_id, relation));"
                "CREATE TABLE IF NOT EXISTS managed_services ("
                "service_id TEXT PRIMARY KEY, project_id TEXT NOT NULL REFERENCES projects(project_id), "
                "name TEXT NOT NULL, command TEXT NOT NULL, arguments_json TEXT NOT NULL, "
                "working_directory TEXT NOT NULL, port INTEGER NOT NULL, health_path TEXT NOT NULL, "
                "expected_status INTEGER NOT NULL, timeout_ms INTEGER NOT NULL DEFAULT 1500, "
                "owner_id TEXT NOT NULL, created_at TEXT NOT NULL, "
                "updated_at TEXT NOT NULL, UNIQUE(project_id,name));"
                "CREATE TABLE IF NOT EXISTS goal_repair_attempts ("
                "attempt_id TEXT PRIMARY KEY, goal_id TEXT NOT NULL REFERENCES goal_contracts(goal_id), "
                "service_id TEXT NOT NULL REFERENCES managed_services(service_id), "
                "status TEXT NOT NULL, idempotency_key TEXT NOT NULL UNIQUE, execution_id TEXT NOT NULL DEFAULT '', "
                "created_at TEXT NOT NULL, updated_at TEXT NOT NULL, detail TEXT NOT NULL DEFAULT '');"
                "CREATE TABLE IF NOT EXISTS project_tasks ("
                "task_id TEXT PRIMARY KEY, project_id TEXT NOT NULL REFERENCES projects(project_id), "
                "name TEXT NOT NULL, category TEXT NOT NULL, command TEXT NOT NULL, arguments_json TEXT NOT NULL, "
                "working_directory TEXT NOT NULL, timeout_seconds INTEGER NOT NULL, output_limit INTEGER NOT NULL, "
                "expected_exit_code INTEGER NOT NULL, artifact_path TEXT NOT NULL DEFAULT '', "
                "expected_sha256 TEXT NOT NULL DEFAULT '', "
                "service_id TEXT NOT NULL DEFAULT '', "
                "enabled INTEGER NOT NULL DEFAULT 1, revision INTEGER NOT NULL DEFAULT 1, "
                "created_at TEXT NOT NULL, updated_at TEXT NOT NULL, UNIQUE(project_id,name));"
                "CREATE TABLE IF NOT EXISTS project_task_runs ("
                "run_id TEXT PRIMARY KEY, task_id TEXT NOT NULL REFERENCES project_tasks(task_id), "
                "project_id TEXT NOT NULL REFERENCES projects(project_id), execution_id TEXT NOT NULL UNIQUE, "
                "state TEXT NOT NULL, exit_code INTEGER, stdout TEXT NOT NULL DEFAULT '', stderr TEXT NOT NULL DEFAULT '', "
                "output_digest TEXT NOT NULL DEFAULT '', truncated INTEGER NOT NULL DEFAULT 0, "
                "verification TEXT NOT NULL DEFAULT 'PENDING', started_at TEXT NOT NULL, finished_at TEXT, error TEXT NOT NULL DEFAULT '', "
                "task_revision INTEGER NOT NULL DEFAULT 1, actor_id TEXT NOT NULL DEFAULT '', "
                "authorization TEXT NOT NULL DEFAULT 'UNKNOWN', output_status TEXT NOT NULL DEFAULT 'UNAVAILABLE', "
                "verification_json TEXT NOT NULL DEFAULT '{}');"
                "CREATE INDEX IF NOT EXISTS project_task_runs_task_time ON project_task_runs(task_id,started_at DESC);"
                "CREATE TABLE IF NOT EXISTS project_task_revisions ("
                "task_id TEXT NOT NULL REFERENCES project_tasks(task_id), revision INTEGER NOT NULL, "
                "definition_json TEXT NOT NULL, actor_id TEXT NOT NULL, created_at TEXT NOT NULL, "
                "PRIMARY KEY(task_id,revision));"
                "CREATE TRIGGER IF NOT EXISTS project_task_revisions_no_update BEFORE UPDATE ON project_task_revisions "
                "BEGIN SELECT RAISE(ABORT,'task revisions are immutable'); END;"
                "CREATE TRIGGER IF NOT EXISTS project_task_revisions_no_delete BEFORE DELETE ON project_task_revisions "
                "BEGIN SELECT RAISE(ABORT,'task revisions are immutable'); END;"
                "CREATE TABLE IF NOT EXISTS project_workflows ("
                "workflow_id TEXT PRIMARY KEY, project_id TEXT NOT NULL REFERENCES projects(project_id), "
                "actor_id TEXT NOT NULL, request TEXT NOT NULL, definition_revision INTEGER NOT NULL, "
                "task_id TEXT NOT NULL REFERENCES project_tasks(task_id), task_revision INTEGER NOT NULL, "
                "run_id TEXT NOT NULL DEFAULT '', execution_id TEXT NOT NULL DEFAULT '', "
                "idempotency_key TEXT NOT NULL UNIQUE, state TEXT NOT NULL, "
                "created_at TEXT NOT NULL, updated_at TEXT NOT NULL);"
                "CREATE INDEX IF NOT EXISTS project_workflows_project_time "
                "ON project_workflows(project_id,created_at DESC);"
                "CREATE TABLE IF NOT EXISTS project_workflow_events ("
                "event_id INTEGER PRIMARY KEY AUTOINCREMENT, workflow_id TEXT NOT NULL "
                "REFERENCES project_workflows(workflow_id), state TEXT NOT NULL, detail TEXT NOT NULL, "
                "occurred_at TEXT NOT NULL, execution_id TEXT NOT NULL DEFAULT '');"
                "CREATE INDEX IF NOT EXISTS project_workflow_events_time "
                "ON project_workflow_events(workflow_id,event_id);"
                "CREATE TRIGGER IF NOT EXISTS project_workflow_events_no_update BEFORE UPDATE ON project_workflow_events "
                "BEGIN SELECT RAISE(ABORT,'workflow history is append-only'); END;"
                "CREATE TRIGGER IF NOT EXISTS project_workflow_events_no_delete BEFORE DELETE ON project_workflow_events "
                "BEGIN SELECT RAISE(ABORT,'workflow history is append-only'); END;"
                "CREATE TABLE IF NOT EXISTS project_verification_evidence ("
                "evidence_id TEXT PRIMARY KEY, project_id TEXT NOT NULL REFERENCES projects(project_id), "
                "task_id TEXT NOT NULL REFERENCES project_tasks(task_id), run_id TEXT NOT NULL REFERENCES project_task_runs(run_id), "
                "workflow_id TEXT NOT NULL DEFAULT '', execution_id TEXT NOT NULL, actor_id TEXT NOT NULL, "
                "observer_type TEXT NOT NULL, observer_identity TEXT NOT NULL, observed_at TEXT NOT NULL, "
                "collected_at TEXT NOT NULL, fresh_until TEXT NOT NULL, expected_json TEXT NOT NULL, "
                "observed_json TEXT NOT NULL, verdict TEXT NOT NULL, source_ref TEXT NOT NULL DEFAULT '', "
                "error_category TEXT NOT NULL DEFAULT '', content_digest TEXT NOT NULL DEFAULT '', "
                "provenance_json TEXT NOT NULL, correlation_id TEXT NOT NULL);"
                "CREATE INDEX IF NOT EXISTS project_verification_evidence_project_time "
                "ON project_verification_evidence(project_id,collected_at DESC,evidence_id);"
                "CREATE INDEX IF NOT EXISTS project_verification_evidence_run_time "
                "ON project_verification_evidence(run_id,collected_at DESC,evidence_id);"
                "CREATE TRIGGER IF NOT EXISTS project_verification_evidence_no_update BEFORE UPDATE ON project_verification_evidence "
                "BEGIN SELECT RAISE(ABORT,'verification evidence is immutable'); END;"
                "CREATE TRIGGER IF NOT EXISTS project_verification_evidence_no_delete BEFORE DELETE ON project_verification_evidence "
                "BEGIN SELECT RAISE(ABORT,'verification evidence is immutable'); END;"
                "CREATE TABLE IF NOT EXISTS parallelworld_previews ("
                "preview_id TEXT PRIMARY KEY, project_id TEXT REFERENCES projects(project_id), "
                "actor_id TEXT NOT NULL, workspace_identity TEXT NOT NULL, created_at TEXT NOT NULL, "
                "expires_at TEXT NOT NULL, summary_json TEXT NOT NULL, source_hashes_json TEXT NOT NULL, "
                "target_paths_json TEXT NOT NULL, review_state TEXT NOT NULL, approval_reference TEXT NOT NULL DEFAULT '', "
                "execution_id TEXT NOT NULL DEFAULT '', operation_status_json TEXT NOT NULL, "
                "verification_json TEXT NOT NULL, errors_json TEXT NOT NULL, final_outcome TEXT NOT NULL DEFAULT 'PREVIEWED');"
                "CREATE INDEX IF NOT EXISTS parallelworld_previews_project_time "
                "ON parallelworld_previews(project_id,created_at DESC,preview_id);"
                "CREATE TABLE IF NOT EXISTS parallelworld_preview_events ("
                "event_id INTEGER PRIMARY KEY AUTOINCREMENT, preview_id TEXT NOT NULL REFERENCES parallelworld_previews(preview_id), "
                "state TEXT NOT NULL, detail TEXT NOT NULL, occurred_at TEXT NOT NULL, execution_id TEXT NOT NULL DEFAULT '');"
                "CREATE INDEX IF NOT EXISTS parallelworld_preview_events_time "
                "ON parallelworld_preview_events(preview_id,event_id);"
                "CREATE TRIGGER IF NOT EXISTS parallelworld_preview_events_no_update BEFORE UPDATE ON parallelworld_preview_events "
                "BEGIN SELECT RAISE(ABORT,'ParallelWorld preview history is append-only'); END;"
                "CREATE TRIGGER IF NOT EXISTS parallelworld_preview_events_no_delete BEFORE DELETE ON parallelworld_preview_events "
                "BEGIN SELECT RAISE(ABORT,'ParallelWorld preview history is append-only'); END;"
            )
            goal_columns = {
                str(row[1]) for row in self.db.execute("PRAGMA table_info(goal_contracts)").fetchall()
            }
            if "monitoring_enabled" not in goal_columns:
                self.db.execute(
                    "ALTER TABLE goal_contracts ADD COLUMN monitoring_enabled INTEGER NOT NULL DEFAULT 0"
                )
            service_columns = {
                str(row[1]) for row in self.db.execute("PRAGMA table_info(managed_services)").fetchall()
            }
            if "timeout_ms" not in service_columns:
                self.db.execute(
                    "ALTER TABLE managed_services ADD COLUMN timeout_ms INTEGER NOT NULL DEFAULT 1500"
                )
            run_columns = {str(row[1]) for row in self.db.execute("PRAGMA table_info(project_task_runs)").fetchall()}
            for name, declaration in (
                ("task_revision", "INTEGER NOT NULL DEFAULT 1"),
                ("actor_id", "TEXT NOT NULL DEFAULT ''"),
                ("authorization", "TEXT NOT NULL DEFAULT 'UNKNOWN'"),
                ("output_status", "TEXT NOT NULL DEFAULT 'UNAVAILABLE'"),
                ("verification_json", "TEXT NOT NULL DEFAULT '{}'"),
            ):
                if name not in run_columns:
                    self.db.execute(f"ALTER TABLE project_task_runs ADD COLUMN {name} {declaration}")
            task_columns = {str(row[1]) for row in self.db.execute("PRAGMA table_info(project_tasks)").fetchall()}
            if "expected_sha256" not in task_columns:
                self.db.execute("ALTER TABLE project_tasks ADD COLUMN expected_sha256 TEXT NOT NULL DEFAULT ''")
            if "service_id" not in task_columns:
                self.db.execute("ALTER TABLE project_tasks ADD COLUMN service_id TEXT NOT NULL DEFAULT ''")
            # A service may declare which other services it needs. Only a declaration
            # counts: a dependency inferred from a shared port or a similar name is a
            # guess, and refusing a repair on a guess is its own kind of wrong.
            service_columns = {
                str(row[1]) for row in self.db.execute("PRAGMA table_info(managed_services)").fetchall()
            }
            if "depends_on_json" not in service_columns:
                self.db.execute(
                    "ALTER TABLE managed_services ADD COLUMN depends_on_json TEXT NOT NULL DEFAULT '[]'"
                )
            self.db.execute("UPDATE project_goal_schema SET version=11 WHERE singleton=1")
            for task_row in self.db.execute("SELECT * FROM project_tasks").fetchall():
                self._save_task_revision(self._task(task_row), actor_id="migration")
            # Resource relationships the platform observed for itself. Its own table so a
            # project's registry and its dependency graph can be read independently, and
            # so the graph can outlive any one mission that cited it.
            self.db.executescript(
                "CREATE TABLE IF NOT EXISTS project_resource_edges ("
                "edge_id TEXT PRIMARY KEY, source_key TEXT NOT NULL, "
                "target_key TEXT NOT NULL, kind TEXT NOT NULL, provenance TEXT NOT NULL, "
                "scope TEXT NOT NULL DEFAULT '', stale INTEGER NOT NULL DEFAULT 0, "
                "created_at REAL NOT NULL DEFAULT 0, verified_at REAL, "
                "payload TEXT NOT NULL);"
                "CREATE INDEX IF NOT EXISTS project_resource_edges_source "
                "ON project_resource_edges (source_key, stale);"
            )
            self.db.execute("UPDATE project_goal_schema SET version=12 WHERE singleton=1")
            # A managed service is a definition, not just a row: what it runs, where, and
            # how its health is judged. A repair approved against one definition must not
            # run against another, so the definition needs a version anyone can cite and
            # an immutable history nobody can rewrite. The revision is what an approval
            # binds to; `service_id` stays the stable identity across revisions.
            service_columns = {
                str(row[1]) for row in self.db.execute("PRAGMA table_info(managed_services)").fetchall()
            }
            if "revision" not in service_columns:
                self.db.execute(
                    "ALTER TABLE managed_services ADD COLUMN revision INTEGER NOT NULL DEFAULT 1"
                )
            if "revision_digest" not in service_columns:
                self.db.execute(
                    "ALTER TABLE managed_services ADD COLUMN revision_digest TEXT NOT NULL DEFAULT ''"
                )
            self.db.executescript(
                "CREATE TABLE IF NOT EXISTS managed_service_revisions ("
                "service_id TEXT NOT NULL REFERENCES managed_services(service_id), "
                "revision INTEGER NOT NULL, definition_json TEXT NOT NULL, "
                "digest TEXT NOT NULL, actor_id TEXT NOT NULL, reason TEXT NOT NULL DEFAULT '', "
                "created_at TEXT NOT NULL, PRIMARY KEY(service_id,revision));"
                "CREATE TRIGGER IF NOT EXISTS managed_service_revisions_no_update "
                "BEFORE UPDATE ON managed_service_revisions "
                "BEGIN SELECT RAISE(ABORT,'service revisions are immutable'); END;"
                "CREATE TRIGGER IF NOT EXISTS managed_service_revisions_no_delete "
                "BEFORE DELETE ON managed_service_revisions "
                "BEGIN SELECT RAISE(ABORT,'service revisions are immutable'); END;"
            )
            self.db.execute("UPDATE project_goal_schema SET version=13 WHERE singleton=1")
            # Backfill: a row that predates revisions is revision 1 under exactly the
            # definition it already runs. There is no honest way to claim more, and
            # leaving the digest empty would make a legacy approval unbindable.
            for row in self.db.execute(
                "SELECT * FROM managed_services WHERE revision_digest=''"
            ).fetchall():
                service = self._service(row)
                self._save_service_revision(
                    service, revision=service.get("revision") or 1, actor_id="migration",
                    reason="recorded when service revisions were introduced",
                )

    @staticmethod
    def _project(row: sqlite3.Row) -> dict[str, Any]:
        data = dict(row)
        data["kinds"] = json.loads(data.pop("kinds_json"))
        data["scripts"] = json.loads(data.pop("scripts_json"))
        return data

    @staticmethod
    def _goal(row: sqlite3.Row) -> dict[str, Any]:
        data = dict(row)
        for source, target in (("expected_json", "expected"), ("recovery_json", "recovery")):
            data[target] = json.loads(data.pop(source))
        return data

    def register_project(
        self, *, name: str, root: str, kind: str, kinds: list[str],
        scripts: list[str], owner_id: str,
    ) -> dict[str, Any]:
        project_id = uuid.uuid4().hex
        now = _now()
        with self.db:
            self.db.execute(
                "INSERT INTO projects(project_id,name,root,kind,kinds_json,scripts_json,owner_id,created_at,updated_at) "
                "VALUES(?,?,?,?,?,?,?,?,?)",
                (project_id, name, root, kind, json.dumps(kinds), json.dumps(scripts), owner_id, now, now),
            )
        return self.get_project(project_id)  # type: ignore[return-value]

    def get_project(self, project_id: str) -> dict[str, Any] | None:
        row = self.db.execute("SELECT * FROM projects WHERE project_id=?", (project_id,)).fetchone()
        return self._project(row) if row else None

    def register_task(self, *, project_id: str, name: str, category: str, command: str,
                      arguments: list[str], working_directory: str, timeout_seconds: int,
                      output_limit: int, expected_exit_code: int, artifact_path: str = "",
                      expected_sha256: str = "", service_id: str = "",
                      actor_id: str = "") -> dict[str, Any]:
        task_id = uuid.uuid4().hex
        now = _now()
        with self.db:
            self.db.execute(
                "INSERT INTO project_tasks(task_id,project_id,name,category,command,arguments_json,working_directory,"
                "timeout_seconds,output_limit,expected_exit_code,artifact_path,expected_sha256,service_id,created_at,updated_at) "
                "VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
                (task_id, project_id, name, category, command, json.dumps(arguments), working_directory,
                 timeout_seconds, output_limit, expected_exit_code, artifact_path, expected_sha256, service_id, now, now),
            )
            task = self.get_task(task_id)
            assert task is not None
            self._save_task_revision(task, actor_id=actor_id)
        return self.get_task(task_id)  # type: ignore[return-value]

    @staticmethod
    def _task(row: sqlite3.Row) -> dict[str, Any]:
        data = dict(row)
        data["arguments"] = json.loads(data.pop("arguments_json"))
        data["enabled"] = bool(data["enabled"])
        return data

    def get_task(self, task_id: str) -> dict[str, Any] | None:
        row = self.db.execute("SELECT * FROM project_tasks WHERE task_id=?", (task_id,)).fetchone()
        return self._task(row) if row else None

    def list_tasks(self, project_id: str) -> list[dict[str, Any]]:
        rows = self.db.execute("SELECT * FROM project_tasks WHERE project_id=? ORDER BY name COLLATE NOCASE", (project_id,)).fetchall()
        return [self._task(row) for row in rows]

    @staticmethod
    def _revision_definition(task: dict[str, Any]) -> dict[str, Any]:
        fields = ("task_id", "project_id", "name", "category", "command", "arguments",
                  "working_directory", "timeout_seconds", "output_limit", "expected_exit_code",
                  "artifact_path", "expected_sha256", "service_id", "enabled", "revision")
        return {field: task[field] for field in fields}

    def _save_task_revision(self, task: dict[str, Any], *, actor_id: str) -> None:
        self.db.execute(
            "INSERT OR IGNORE INTO project_task_revisions(task_id,revision,definition_json,actor_id,created_at) "
            "VALUES(?,?,?,?,?)",
            (task["task_id"], task["revision"], json.dumps(self._revision_definition(task), sort_keys=True),
             actor_id, task["updated_at"]),
        )

    def get_task_revision(self, task_id: str, revision: int) -> dict[str, Any] | None:
        row = self.db.execute(
            "SELECT * FROM project_task_revisions WHERE task_id=? AND revision=?", (task_id, revision),
        ).fetchone()
        if row is None:
            return None
        return {**dict(row), "definition": json.loads(row["definition_json"])}

    def list_task_revisions(self, task_id: str) -> list[dict[str, Any]]:
        rows = self.db.execute(
            "SELECT * FROM project_task_revisions WHERE task_id=? ORDER BY revision DESC", (task_id,),
        ).fetchall()
        return [{**dict(row), "definition": json.loads(row["definition_json"])} for row in rows]

    def update_task(self, task_id: str, *, expected_revision: int, definition: dict[str, Any],
                    actor_id: str) -> dict[str, Any] | None:
        allowed = ("name", "category", "command", "arguments", "working_directory", "timeout_seconds",
                   "output_limit", "expected_exit_code", "artifact_path", "expected_sha256", "service_id")
        now = _now()
        with self.db:
            values = [definition[field] for field in allowed]
            cursor = self.db.execute(
                "UPDATE project_tasks SET name=?,category=?,command=?,arguments_json=?,working_directory=?,"
                "timeout_seconds=?,output_limit=?,expected_exit_code=?,artifact_path=?,expected_sha256=?,service_id=?,"
                "revision=revision+1,updated_at=? WHERE task_id=? AND revision=? AND enabled=1",
                (*[json.dumps(value) if field == "arguments" else value for field, value in zip(allowed, values, strict=True)],
                 now, task_id, expected_revision),
            )
            if cursor.rowcount != 1:
                return None
            task = self.get_task(task_id)
            assert task is not None
            self._save_task_revision(task, actor_id=actor_id)
        return self.get_task(task_id)

    def record_task_run(self, *, task_id: str, project_id: str, execution_id: str, state: str,
                        exit_code: int | None, stdout: str, stderr: str, output_digest: str,
                        truncated: bool, verification: str, started_at: str, finished_at: str | None,
                        error: str = "", task_revision: int = 1, actor_id: str = "",
                        authorization: str = "UNKNOWN", output_status: str = "UNAVAILABLE",
                        verification_detail: dict[str, Any] | None = None) -> dict[str, Any]:
        run_id = uuid.uuid4().hex
        with self.db:
            if self.get_task_revision(task_id, task_revision) is None:
                raise ValueError("task run revision is not registered")
            self.db.execute(
                "INSERT INTO project_task_runs(run_id,task_id,project_id,execution_id,state,exit_code,stdout,stderr,"
                "output_digest,truncated,verification,started_at,finished_at,error,task_revision,actor_id,authorization,output_status,verification_json) "
                "VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
                (run_id,task_id,project_id,execution_id,state,exit_code,stdout,stderr,output_digest,int(truncated),
                 verification,started_at,finished_at,error[:1000],task_revision,actor_id,authorization,output_status,
                 json.dumps(verification_detail or {}, sort_keys=True)),
            )
        return dict(self.db.execute("SELECT * FROM project_task_runs WHERE run_id=?", (run_id,)).fetchone())

    def list_task_runs(self, project_id: str, *, limit: int = 50, offset: int = 0) -> list[dict[str, Any]]:
        rows = self.db.execute("SELECT * FROM project_task_runs WHERE project_id=? ORDER BY started_at DESC LIMIT ? OFFSET ?",
                               (project_id, limit, offset)).fetchall()
        return [self._task_run(row) for row in rows]

    @staticmethod
    def _task_run(row: sqlite3.Row) -> dict[str, Any]:
        data = dict(row)
        data["verification_detail"] = json.loads(data.pop("verification_json", "{}"))
        # Output is served only by the actor-scoped transient endpoint; never put it in listings.
        data.pop("stdout", None)
        data.pop("stderr", None)
        return data

    def update_task_run(self, execution_id: str, *, state: str, exit_code: int | None,
                        finished_at: str | None, error: str, authorization: str,
                        verification: str, verification_detail: dict[str, Any], output_digest: str | None = None,
                        output_status: str | None = None, truncated: bool | None = None) -> dict[str, Any] | None:
        with self.db:
            self.db.execute(
                "UPDATE project_task_runs SET state=?,exit_code=?,finished_at=?,error=?,authorization=?,verification=?,verification_json=?, "
                "output_digest=COALESCE(?,output_digest),output_status=COALESCE(?,output_status),truncated=COALESCE(?,truncated) "
                "WHERE execution_id=?",
                (state, exit_code, finished_at, error[:1000], authorization, verification,
                 json.dumps(verification_detail, sort_keys=True), output_digest, output_status,
                 int(truncated) if truncated is not None else None, execution_id),
            )
        row = self.db.execute("SELECT * FROM project_task_runs WHERE execution_id=?", (execution_id,)).fetchone()
        return self._task_run(row) if row else None

    def task_run(self, run_id: str) -> dict[str, Any] | None:
        row = self.db.execute("SELECT * FROM project_task_runs WHERE run_id=?", (run_id,)).fetchone()
        return self._task_run(row) if row else None

    def record_verification_evidence(
        self, *, project_id: str, task_id: str, run_id: str, workflow_id: str,
        execution_id: str, actor_id: str, observer_type: str, observer_identity: str,
        observed_at: str, collected_at: str, fresh_until: str, expected: dict[str, Any],
        observed: dict[str, Any], verdict: str, source_ref: str, error_category: str,
        content_digest: str, provenance: dict[str, Any], correlation_id: str,
    ) -> dict[str, Any]:
        evidence_id = uuid.uuid4().hex
        with self.db:
            self.db.execute(
                "INSERT INTO project_verification_evidence(evidence_id,project_id,task_id,run_id,workflow_id,"
                "execution_id,actor_id,observer_type,observer_identity,observed_at,collected_at,fresh_until,"
                "expected_json,observed_json,verdict,source_ref,error_category,content_digest,provenance_json,correlation_id) "
                "VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
                (evidence_id,project_id,task_id,run_id,workflow_id,execution_id,actor_id,observer_type,
                 observer_identity,observed_at,collected_at,fresh_until,json.dumps(expected,sort_keys=True),
                 json.dumps(observed,sort_keys=True),verdict,source_ref,error_category,content_digest,
                 json.dumps(provenance,sort_keys=True),correlation_id),
            )
        return self.get_verification_evidence(evidence_id)  # type: ignore[return-value]

    def get_verification_evidence(self, evidence_id: str) -> dict[str, Any] | None:
        row = self.db.execute(
            "SELECT * FROM project_verification_evidence WHERE evidence_id=?", (evidence_id,),
        ).fetchone()
        return self._verification_evidence(row) if row else None

    def list_verification_evidence(
        self, project_id: str, *, run_id: str = "", verdict: str = "", observer_type: str = "",
        since: str = "", until: str = "", limit: int = 50, offset: int = 0,
    ) -> list[dict[str, Any]]:
        clauses = ["project_id=?"]
        params: list[Any] = [project_id]
        for column, value in (("run_id", run_id), ("verdict", verdict),
                              ("observer_type", observer_type)):
            if value:
                clauses.append(f"{column}=?")
                params.append(value)
        if since:
            clauses.append("collected_at>=?")
            params.append(since)
        if until:
            clauses.append("collected_at<=?")
            params.append(until)
        params.extend((limit, offset))
        rows = self.db.execute(
            "SELECT * FROM project_verification_evidence WHERE " + " AND ".join(clauses) +
            " ORDER BY collected_at DESC,evidence_id DESC LIMIT ? OFFSET ?", params,
        ).fetchall()
        return [self._verification_evidence(row) for row in rows]

    @staticmethod
    def _verification_evidence(row: sqlite3.Row) -> dict[str, Any]:
        data = dict(row)
        for source, target in (("expected_json","expected"),("observed_json","observed"),
                               ("provenance_json","provenance")):
            data[target] = json.loads(data.pop(source))
        return data

    def create_parallelworld_preview(
        self, *, preview_id: str, project_id: str | None, actor_id: str, workspace_identity: str,
        created_at: str, expires_at: str, summary: dict[str, Any], source_hashes: dict[str, str],
        target_paths: list[str], operation_status: list[dict[str, Any]], correlation_id: str,
    ) -> dict[str, Any]:
        with self.db:
            self.db.execute(
                "INSERT INTO parallelworld_previews(preview_id,project_id,actor_id,workspace_identity,created_at,"
                "expires_at,summary_json,source_hashes_json,target_paths_json,review_state,approval_reference,"
                "execution_id,operation_status_json,verification_json,errors_json,final_outcome) "
                "VALUES(?,?,?,?,?,?,?,?,?,'PREVIEWED','','',?,'{}','[]','PREVIEWED')",
                (preview_id,project_id,actor_id,workspace_identity,created_at,expires_at,
                 json.dumps(summary,sort_keys=True),json.dumps(source_hashes,sort_keys=True),
                 json.dumps(target_paths,sort_keys=True),json.dumps(operation_status,sort_keys=True)),
            )
            self.db.execute(
                "INSERT INTO parallelworld_preview_events(preview_id,state,detail,occurred_at) VALUES(?,?,?,?)",
                (preview_id,"PREVIEWED",json.dumps({"correlation_id":correlation_id},sort_keys=True),created_at),
            )
        return self.get_parallelworld_preview(preview_id)  # type: ignore[return-value]

    def get_parallelworld_preview(self, preview_id: str) -> dict[str, Any] | None:
        row = self.db.execute("SELECT * FROM parallelworld_previews WHERE preview_id=?",(preview_id,)).fetchone()
        return self._parallelworld_preview(row) if row else None

    def list_parallelworld_previews(
        self, *, project_id: str | None = None, actor_id: str = "", limit: int = 50, offset: int = 0,
    ) -> list[dict[str, Any]]:
        query = "SELECT * FROM parallelworld_previews WHERE actor_id=?"
        params: list[Any] = [actor_id]
        if project_id is not None:
            query += " AND project_id=?"
            params.append(project_id)
        query += " ORDER BY created_at DESC,preview_id DESC LIMIT ? OFFSET ?"
        params.extend((limit,offset))
        return [self._parallelworld_preview(row) for row in self.db.execute(query,params).fetchall()]

    def update_parallelworld_preview(
        self, preview_id: str, *, review_state: str, execution_id: str, operation_status: list[dict[str, Any]],
        verification: dict[str, Any], errors: list[str], final_outcome: str, occurred_at: str,
        approval_reference: str = "",
    ) -> dict[str, Any] | None:
        current = self.get_parallelworld_preview(preview_id)
        if current is None:
            return None
        state_changed = current["review_state"] != review_state or current["final_outcome"] != final_outcome
        with self.db:
            self.db.execute(
                "UPDATE parallelworld_previews SET review_state=?,approval_reference=COALESCE(NULLIF(?,''),approval_reference),"
                "execution_id=COALESCE(NULLIF(?,''),execution_id),operation_status_json=?,verification_json=?,errors_json=?,final_outcome=? "
                "WHERE preview_id=?",
                (review_state,approval_reference,execution_id,json.dumps(operation_status,sort_keys=True),
                 json.dumps(verification,sort_keys=True),json.dumps(errors[:24]),final_outcome,preview_id),
            )
            if state_changed:
                self.db.execute(
                    "INSERT INTO parallelworld_preview_events(preview_id,state,detail,occurred_at,execution_id) VALUES(?,?,?,?,?)",
                    (preview_id,review_state,json.dumps({"final_outcome":final_outcome},sort_keys=True),occurred_at,execution_id),
                )
        return self.get_parallelworld_preview(preview_id)

    def _parallelworld_preview(self, row: sqlite3.Row) -> dict[str, Any]:
        data = dict(row)
        for source,target in (("summary_json","summary"),("source_hashes_json","source_hashes"),
                              ("target_paths_json","target_paths"),("operation_status_json","operation_status"),
                              ("verification_json","verification"),("errors_json","errors")):
            data[target] = json.loads(data.pop(source))
        data["events"] = [dict(event) for event in self.db.execute(
            "SELECT * FROM parallelworld_preview_events WHERE preview_id=? ORDER BY event_id",
            (data["preview_id"],),
        ).fetchall()]
        return data

    def set_task_enabled(self, task_id: str, *, enabled: bool, expected_revision: int,
                         actor_id: str) -> dict[str, Any] | None:
        now = _now()
        with self.db:
            cursor = self.db.execute(
                "UPDATE project_tasks SET enabled=?,revision=revision+1,updated_at=? "
                "WHERE task_id=? AND revision=?",
                (int(enabled), now, task_id, expected_revision),
            )
            if cursor.rowcount != 1:
                return None
            task = self.get_task(task_id)
            assert task is not None
            self._save_task_revision(task, actor_id=actor_id)
        return self.get_task(task_id)

    def disable_task(self, task_id: str, *, actor_id: str = "") -> dict[str, Any] | None:
        task = self.get_task(task_id)
        if task is None:
            return None
        if not task["enabled"]:
            return task
        return self.set_task_enabled(task_id, enabled=False, expected_revision=task["revision"], actor_id=actor_id)

    def list_projects(self, *, include_archived: bool = False) -> list[dict[str, Any]]:
        query = "SELECT * FROM projects"
        if not include_archived:
            query += " WHERE archived_at IS NULL"
        query += " ORDER BY name COLLATE NOCASE, project_id"
        return [self._project(row) for row in self.db.execute(query).fetchall()]

    def select_project(self, project_id: str) -> dict[str, Any] | None:
        project = self.get_project(project_id)
        if project is None or project["archived_at"] is not None:
            return None
        with self.db:
            self.db.execute(
                "INSERT OR REPLACE INTO project_selection(selection_id,project_id,selected_at) "
                "VALUES(1,?,?)", (project_id, _now()),
            )
        return project

    def selected_project(self) -> dict[str, Any] | None:
        row = self.db.execute(
            "SELECT p.* FROM projects p JOIN project_selection s USING(project_id) "
            "WHERE s.selection_id=1 AND p.archived_at IS NULL"
        ).fetchone()
        return self._project(row) if row else None

    def create_project_workflow(
        self, *, project_id: str, actor_id: str, request: str, task_id: str,
        task_revision: int, run_id: str, execution_id: str, idempotency_key: str,
        state: str, detail: str,
    ) -> dict[str, Any]:
        now = _now()
        workflow_id = uuid.uuid4().hex
        with self.db:
            self.db.execute(
                "INSERT INTO project_workflows(workflow_id,project_id,actor_id,request,definition_revision,"
                "task_id,task_revision,run_id,execution_id,idempotency_key,state,created_at,updated_at) "
                "VALUES(?,?,?,?,1,?,?,?,?,?,?,?,?)",
                (workflow_id, project_id, actor_id, request[:500], task_id, task_revision, run_id,
                 execution_id, idempotency_key, state, now, now),
            )
            self.db.execute(
                "INSERT INTO project_workflow_events(workflow_id,state,detail,occurred_at,execution_id) "
                "VALUES(?,?,?,?,?)", (workflow_id, state, detail[:1000], now, execution_id),
            )
        return self.get_project_workflow(workflow_id)  # type: ignore[return-value]

    def get_project_workflow(self, workflow_id: str) -> dict[str, Any] | None:
        row = self.db.execute("SELECT * FROM project_workflows WHERE workflow_id=?", (workflow_id,)).fetchone()
        if row is None:
            return None
        result = dict(row)
        result["events"] = [dict(item) for item in self.db.execute(
            "SELECT * FROM project_workflow_events WHERE workflow_id=? ORDER BY event_id", (workflow_id,),
        ).fetchall()]
        return result

    def get_project_workflow_by_key(self, idempotency_key: str) -> dict[str, Any] | None:
        row = self.db.execute(
            "SELECT workflow_id FROM project_workflows WHERE idempotency_key=?", (idempotency_key,),
        ).fetchone()
        return self.get_project_workflow(str(row[0])) if row else None

    def list_project_workflows(self, project_id: str, *, limit: int = 50, offset: int = 0) -> list[dict[str, Any]]:
        rows = self.db.execute(
            "SELECT workflow_id FROM project_workflows WHERE project_id=? ORDER BY created_at DESC LIMIT ? OFFSET ?",
            (project_id, limit, offset),
        ).fetchall()
        return [workflow for row in rows if (workflow := self.get_project_workflow(str(row[0]))) is not None]

    def update_project_workflow(self, workflow_id: str, *, state: str, detail: str,
                                execution_id: str = "", run_id: str = "") -> dict[str, Any] | None:
        now = _now()
        with self.db:
            current = self.db.execute(
                "SELECT state,execution_id,run_id FROM project_workflows WHERE workflow_id=?", (workflow_id,),
            ).fetchone()
            if current is None:
                return None
            effective_execution = execution_id or str(current["execution_id"])
            effective_run = run_id or str(current["run_id"])
            if current["state"] != state or effective_execution != current["execution_id"] or effective_run != current["run_id"]:
                self.db.execute(
                    "UPDATE project_workflows SET state=?,execution_id=?,run_id=?,updated_at=? WHERE workflow_id=?",
                    (state, effective_execution, effective_run, now, workflow_id),
                )
                if current["state"] != state:
                    self.db.execute(
                        "INSERT INTO project_workflow_events(workflow_id,state,detail,occurred_at,execution_id) "
                        "VALUES(?,?,?,?,?)", (workflow_id, state, detail[:1000], now, effective_execution),
                    )
        return self.get_project_workflow(workflow_id)

    def register_service(
        self, *, project_id: str, name: str, command: str, arguments: list[str],
        working_directory: str, port: int, health_path: str, expected_status: int,
        owner_id: str, timeout_ms: int = 1500, depends_on: list[str] | None = None,
    ) -> dict[str, Any]:
        service_id = uuid.uuid4().hex
        now = _now()
        with self.db:
            self.db.execute(
                "INSERT INTO managed_services(service_id,project_id,name,command,arguments_json,"
                "working_directory,port,health_path,expected_status,timeout_ms,owner_id,created_at,updated_at,"
                "depends_on_json) "
                "VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
                (service_id, project_id, name, command, json.dumps(arguments),
                 working_directory, port, health_path, expected_status, timeout_ms, owner_id, now, now,
                 json.dumps(sorted(set(depends_on or [])))),
            )
            # Registration is revision 1. Recording it now, inside the same transaction,
            # is what makes the definition citable: a proposal can bind to it before
            # anything has had a chance to change it.
            self._save_service_revision(
                self.get_service(service_id) or {"service_id": service_id},
                revision=1, actor_id=owner_id, reason="registered",
            )
        return self.get_service(service_id)  # type: ignore[return-value]

    def get_service(self, service_id: str) -> dict[str, Any] | None:
        row = self.db.execute(
            "SELECT * FROM managed_services WHERE service_id=?", (service_id,),
        ).fetchone()
        if not row:
            return None
        return self._service(row)

    @staticmethod
    def _service(row: sqlite3.Row) -> dict[str, Any]:
        """A service row as a caller reads it, with its declared dependencies parsed."""
        data = dict(row)
        data["arguments"] = json.loads(data.pop("arguments_json"))
        raw = data.pop("depends_on_json", "[]")
        try:
            declared = json.loads(raw) if raw else []
        except ValueError:
            declared = []
        data["depends_on"] = [str(item) for item in declared] if isinstance(declared, list) else []
        return data

    def list_services(self, project_id: str) -> list[dict[str, Any]]:
        rows = self.db.execute(
            "SELECT * FROM managed_services WHERE project_id=? ORDER BY name COLLATE NOCASE",
            (project_id,),
        ).fetchall()
        return [self._service(row) for row in rows]

    # -- service definition revisions --------------------------------------
    #: The fields a running process's identity and authority depend on. A change to any
    #: of them is a new definition that an older approval must not authorise. Display
    #: name, owner and timestamps are deliberately absent: renaming a service is not a
    #: different process, and refusing around it would be noise.
    SERVICE_CONSEQUENTIAL_FIELDS = (
        "service_id", "project_id", "command", "arguments", "working_directory",
        "port", "health_path", "expected_status", "timeout_ms", "depends_on",
    )

    @classmethod
    def service_definition(cls, service: dict[str, Any]) -> dict[str, Any]:
        """The canonical definition a revision digest is computed over."""
        return {
            field: service.get(field) for field in cls.SERVICE_CONSEQUENTIAL_FIELDS
        }

    @classmethod
    def service_digest(cls, service: dict[str, Any]) -> str:
        canonical = json.dumps(
            cls.service_definition(service), sort_keys=True, separators=(",", ":"),
            ensure_ascii=False, default=str,
        )
        return hashlib.sha256(canonical.encode("utf-8")).hexdigest()

    def _save_service_revision(
        self, service: dict[str, Any], *, revision: int, actor_id: str, reason: str = "",
    ) -> None:
        """Record one definition immutably, and point the service row at it.

        Written once per revision: the trigger above refuses an update, so a caller that
        re-saves the same revision cannot quietly rewrite history.
        """
        definition = self.service_definition(service)
        digest = self.service_digest(service)
        self.db.execute(
            "INSERT OR IGNORE INTO managed_service_revisions"
            "(service_id,revision,definition_json,digest,actor_id,reason,created_at) "
            "VALUES(?,?,?,?,?,?,?)",
            (service["service_id"], revision,
             json.dumps(definition, sort_keys=True, separators=(",", ":"), default=str),
             digest, actor_id, reason, _now()),
        )
        self.db.execute(
            "UPDATE managed_services SET revision=?, revision_digest=?, updated_at=? "
            "WHERE service_id=?",
            (revision, digest, _now(), service["service_id"]),
        )

    def get_service_revision(self, service_id: str, revision: int) -> dict[str, Any] | None:
        row = self.db.execute(
            "SELECT * FROM managed_service_revisions WHERE service_id=? AND revision=?",
            (service_id, revision),
        ).fetchone()
        if row is None:
            return None
        return {**dict(row), "definition": json.loads(row["definition_json"])}

    def list_service_revisions(self, service_id: str) -> list[dict[str, Any]]:
        rows = self.db.execute(
            "SELECT * FROM managed_service_revisions WHERE service_id=? ORDER BY revision DESC",
            (service_id,),
        ).fetchall()
        return [{**dict(row), "definition": json.loads(row["definition_json"])} for row in rows]

    def revise_service(
        self, service_id: str, changes: dict[str, Any], *, actor_id: str, reason: str = "",
    ) -> dict[str, Any]:
        """Replace the mutable part of a definition with ``changes``, as a new revision.

        Only consequential fields may be supplied by a caller; the stable id and the
        project are never taken from the body. A change that leaves the definition
        identical is not a revision — it would churn an approval's binding for nothing.
        """
        current = self.get_service(service_id)
        if current is None:
            raise KeyError(service_id)
        unknown = set(changes) - set(self.SERVICE_CONSEQUENTIAL_FIELDS)
        if unknown:
            raise ValueError(f"not a consequential service field: {sorted(unknown)}")
        candidate = {**current, **changes}
        if self.service_digest(candidate) == current.get("revision_digest"):
            return current
        revision = int(current.get("revision") or 1) + 1
        with self.db:
            # The row still holds the old definition at this point, so the change has to
            # be written first — the revision record is built from what the service *is*
            # after the update, not from what it was.
            assignments, values = [], []
            for field, value in changes.items():
                if field == "arguments":
                    assignments.append("arguments_json=?")
                    values.append(json.dumps(value))
                elif field == "depends_on":
                    assignments.append("depends_on_json=?")
                    values.append(json.dumps(sorted(set(value))))
                else:
                    assignments.append(f"{field}=?")
                    values.append(value)
            self.db.execute(
                f"UPDATE managed_services SET {', '.join(assignments)} WHERE service_id=?",
                (*values, service_id),
            )
            self._save_service_revision(
                self.get_service(service_id) or candidate,
                revision=revision, actor_id=actor_id, reason=reason,
            )
        return self.get_service(service_id)  # type: ignore[return-value]

    # -- resource graph -----------------------------------------------------
    def save_resource_edges(self, edges: list[dict[str, Any]]) -> int:
        """Persist resource relationships, replacing an edge whose content changed.

        Edges are merged by id, not appended: re-observing the same relationship must not
        grow the table, and an edge whose provenance improved (inferred → observed) is
        the same edge with a better reason to believe it.
        """
        written = 0
        with self.db:
            for edge in edges:
                source = edge.get("source") or {}
                target = edge.get("target") or {}
                if not source.get("identity") or not target.get("identity"):
                    continue
                self.db.execute(
                    "INSERT INTO project_resource_edges (edge_id, source_key, target_key, "
                    " kind, provenance, scope, stale, created_at, verified_at, payload) "
                    "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?) "
                    "ON CONFLICT(edge_id) DO UPDATE SET provenance=excluded.provenance, "
                    " stale=excluded.stale, verified_at=excluded.verified_at, "
                    " payload=excluded.payload",
                    (
                        str(edge.get("edge_id") or ""),
                        _edge_key(source),
                        _edge_key(target),
                        str(edge.get("kind") or ""),
                        str(edge.get("provenance") or "inferred"),
                        str(target.get("scope") or source.get("scope") or ""),
                        1 if edge.get("stale") else 0,
                        float(edge.get("created_at") or 0.0),
                        edge.get("verified_at"),
                        json.dumps(edge, sort_keys=True, default=str),
                    ),
                )
                written += 1
        return written

    def resource_edges(self, *, include_stale: bool = False) -> list[dict[str, Any]]:
        sql = "SELECT payload FROM project_resource_edges"
        if not include_stale:
            sql += " WHERE stale = 0"
        return [json.loads(row[0]) for row in self.db.execute(sql).fetchall()]

    def edges_from(self, source_key: str, kind: str = "") -> list[dict[str, Any]]:
        sql = ("SELECT payload FROM project_resource_edges "
               "WHERE source_key=? AND stale=0")
        params: list[Any] = [source_key]
        if kind:
            sql += " AND kind=?"
            params.append(kind)
        return [json.loads(row[0]) for row in self.db.execute(sql, params).fetchall()]

    def record_service_event(
        self, service_id: str, *, event_type: str, detail: str, execution_id: str = "",
    ) -> int:
        """Append a service-control event to every goal tracking that service."""
        now = _now()
        with self.db:
            goals = self.db.execute(
                "SELECT goal_id FROM goal_contracts WHERE resource_identity=? "
                "AND contract_type='http_service' AND archived_at IS NULL",
                (service_id,),
            ).fetchall()
            for row in goals:
                goal_id = str(row[0])
                self._event(
                    goal_id, event_type, detail, execution_id=execution_id,
                    evidence={"service_id": service_id},
                )
                if execution_id:
                    self.db.execute(
                        "INSERT OR IGNORE INTO goal_execution_links VALUES(?,?,?,?)",
                        (goal_id, execution_id, "service_control", now),
                    )
        return len(goals)

    def pending_service_executions(self, goal_id: str | None = None) -> list[str]:
        """Return service-control executions whose durable event has no terminal result."""
        query = (
            "SELECT DISTINCT e.execution_id FROM goal_events e "
            "WHERE e.event_type IN ('service.control.awaiting_approval','service.control.executing',"
            "'service.control.verifying','service.control.validating','service.control.authorization') "
            "AND e.execution_id!=''"
        )
        args: list[Any] = []
        if goal_id:
            query += " AND e.goal_id=?"
            args.append(goal_id)
        query += (
            " AND NOT EXISTS (SELECT 1 FROM goal_events terminal "
            "WHERE terminal.goal_id=e.goal_id AND terminal.execution_id=e.execution_id "
            "AND terminal.event_type IN ('service.control.success','service.control.failed',"
            "'service.control.cancelled','service.control.denied','service.control.timeout',"
            "'service.control.interrupted','service.control.partially_completed'))"
        )
        return [str(row[0]) for row in self.db.execute(query, args).fetchall()]

    def reconcile_service_execution(
        self, execution_id: str, *, terminal_state: str, detail: str,
    ) -> int:
        """Append a terminal event once, preserving the original pending event."""
        allowed = {
            "success", "failed", "cancelled", "denied", "timeout", "interrupted",
            "partially_completed",
        }
        if terminal_state not in allowed:
            return 0
        event_type = f"service.control.{terminal_state}"
        now = _now()
        appended = 0
        with self.db:
            goals = self.db.execute(
                "SELECT DISTINCT goal_id FROM goal_events WHERE execution_id=? "
                "AND event_type IN ('service.control.awaiting_approval','service.control.executing',"
                "'service.control.verifying','service.control.validating','service.control.authorization')",
                (execution_id,),
            ).fetchall()
            for row in goals:
                goal_id = str(row[0])
                exists = self.db.execute(
                    "SELECT 1 FROM goal_events WHERE goal_id=? AND execution_id=? AND event_type=?",
                    (goal_id, execution_id, event_type),
                ).fetchone()
                if exists:
                    continue
                self._event(
                    goal_id, event_type, detail, execution_id=execution_id,
                    evidence={"reconciled_from_execution": True},
                )
                self.db.execute(
                    "INSERT OR IGNORE INTO goal_execution_links VALUES(?,?,?,?)",
                    (goal_id, execution_id, "service_control", now),
                )
                appended += 1
        return appended

    def begin_repair(self, goal_id: str, service_id: str, *, budget: int) -> dict[str, Any] | None:
        """Durably reserve one recovery proposal per unhealthy period."""
        now = _now()
        attempt_id = uuid.uuid4().hex
        key = f"goal-repair:{goal_id}:{attempt_id}"
        with self.db:
            prior = self.db.execute(
                "SELECT * FROM goal_repair_attempts WHERE goal_id=? AND status IN "
                "('PENDING_APPROVAL','EXECUTING','INTERRUPTED') ORDER BY created_at DESC LIMIT 1",
                (goal_id,),
            ).fetchone()
            if prior:
                return {**dict(prior), "created": False}
            goal = self.db.execute(
                "SELECT attempts FROM goal_contracts WHERE goal_id=? AND archived_at IS NULL",
                (goal_id,),
            ).fetchone()
            if goal is None or int(goal[0]) >= budget:
                return None
            self.db.execute(
                "INSERT INTO goal_repair_attempts(attempt_id,goal_id,service_id,status,idempotency_key,"
                "execution_id,created_at,updated_at) VALUES(?,?,?,?,?,?,?,?)",
                (attempt_id, goal_id, service_id, "PENDING_APPROVAL", key, "", now, now),
            )
            self.db.execute(
                "UPDATE goal_contracts SET attempts=attempts+1,updated_at=? WHERE goal_id=?",
                (now, goal_id),
            )
            self._event(goal_id, "recovery.pending_approval", "Restart proposal awaits ActionMesh approval")
        row = self.db.execute("SELECT * FROM goal_repair_attempts WHERE attempt_id=?", (attempt_id,)).fetchone()
        return {**dict(row), "created": True} if row else None

    def list_repairs(self, goal_id: str) -> list[dict[str, Any]]:
        rows = self.db.execute(
            "SELECT * FROM goal_repair_attempts WHERE goal_id=? ORDER BY created_at DESC LIMIT 100",
            (goal_id,),
        ).fetchall()
        return [dict(row) for row in rows]

    def finish_repair(
        self, attempt_id: str, *, status: str, execution_id: str = "", detail: str = "",
    ) -> dict[str, Any] | None:
        now = _now()
        with self.db:
            row = self.db.execute(
                "SELECT goal_id,status,execution_id FROM goal_repair_attempts WHERE attempt_id=?",
                (attempt_id,),
            ).fetchone()
            if not row:
                return None
            goal_id = str(row[0])
            previous_status = str(row[1])
            linked_execution = execution_id or str(row[2])
            self.db.execute(
                "UPDATE goal_repair_attempts SET status=?,execution_id=?,updated_at=?,detail=? "
                "WHERE attempt_id=?",
                (status, linked_execution, now, detail[:500], attempt_id),
            )
            if linked_execution:
                self.db.execute(
                    "INSERT OR IGNORE INTO goal_execution_links VALUES(?,?,?,?)",
                    (goal_id, linked_execution, "recovery", now),
                )
            # Dispatch checkpoints and the route's response may both write
            # PENDING_APPROVAL. Keep those idempotent while still recording the
            # execution link; the timeline event belongs to an actual transition.
            if previous_status != status:
                self._event(
                    goal_id, f"recovery.{status.lower()}", detail or f"Recovery {status.lower()}",
                    execution_id=linked_execution,
                )
        result = self.db.execute(
            "SELECT * FROM goal_repair_attempts WHERE attempt_id=?", (attempt_id,),
        ).fetchone()
        return dict(result) if result else None

    def record_repair_dispatch(self, attempt_id: str, *, status: str, execution_id: str) -> None:
        """Persist the execution handle as soon as the orchestrator creates it."""
        with self.db:
            self.db.execute(
                "UPDATE goal_repair_attempts SET status=?,execution_id=?,updated_at=? WHERE attempt_id=?",
                (status, execution_id, _now(), attempt_id),
            )

    def create_goal(
        self, *, project_id: str, owner_id: str, device_id: str, description: str,
        resource_identity: str,
        contract_type: str, expected: dict[str, Any], observer: str, interval_seconds: int,
        recovery: dict[str, Any], attempt_budget: int,
        monitoring_enabled: bool = False,
        baseline_execution_id: str = "",
    ) -> dict[str, Any]:
        goal_id = uuid.uuid4().hex
        now = _now()
        with self.db:
            self.db.execute(
                "INSERT INTO goal_contracts(goal_id,project_id,owner_id,device_id,description,resource_identity,"
                "contract_type,expected_json,observer,interval_seconds,recovery_json,attempt_budget,"
                "monitoring_enabled,state,created_at,updated_at) VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
                (goal_id, project_id, owner_id, device_id, description[:120], resource_identity, contract_type,
                 json.dumps(expected, sort_keys=True), observer, interval_seconds,
                 json.dumps(recovery, sort_keys=True), attempt_budget, int(monitoring_enabled), "ACTIVE", now, now),
            )
            if baseline_execution_id:
                self.db.execute(
                    "INSERT INTO goal_execution_links VALUES(?,?,?,?)",
                    (goal_id, baseline_execution_id, "baseline_capture", now),
                )
            self._event(
                goal_id, "goal.created", "Goal Contract created",
                execution_id=baseline_execution_id,
                evidence={"baseline_capture": baseline_execution_id} if baseline_execution_id else None,
            )
        return self.get_goal(goal_id)  # type: ignore[return-value]

    def get_goal(self, goal_id: str) -> dict[str, Any] | None:
        row = self.db.execute("SELECT * FROM goal_contracts WHERE goal_id=?", (goal_id,)).fetchone()
        return self._goal(row) if row else None

    def list_goals(
        self, *, project_id: str | None = None, include_archived: bool = False,
        limit: int = 100, offset: int = 0,
    ) -> list[dict[str, Any]]:
        where: list[str] = []
        args: list[Any] = []
        if not include_archived:
            where.append("archived_at IS NULL")
        if project_id:
            where.append("project_id=?")
            args.append(project_id)
        query = "SELECT * FROM goal_contracts"
        if where:
            query += " WHERE " + " AND ".join(where)
        query += " ORDER BY created_at DESC, goal_id LIMIT ? OFFSET ?"
        args.extend((limit, offset))
        return [self._goal(row) for row in self.db.execute(query, args).fetchall()]

    def monitored_goals(self) -> list[dict[str, Any]]:
        rows = self.db.execute(
            "SELECT * FROM goal_contracts WHERE state='ACTIVE' AND archived_at IS NULL "
            "AND monitoring_enabled=1 ORDER BY updated_at,goal_id"
        ).fetchall()
        return [self._goal(row) for row in rows]

    def set_state(self, goal_id: str, state: str) -> dict[str, Any] | None:
        now = _now()
        with self.db:
            cursor = self.db.execute(
                "UPDATE goal_contracts SET state=?,updated_at=? WHERE goal_id=? AND archived_at IS NULL",
                (state, now, goal_id),
            )
            if cursor.rowcount:
                self._event(goal_id, f"goal.{state.lower()}", f"Goal {state.lower()}")
        return self.get_goal(goal_id)

    def set_monitoring(self, goal_id: str, enabled: bool) -> dict[str, Any] | None:
        now = _now()
        with self.db:
            cursor = self.db.execute(
                "UPDATE goal_contracts SET monitoring_enabled=?,updated_at=? "
                "WHERE goal_id=? AND archived_at IS NULL",
                (int(enabled), now, goal_id),
            )
            if cursor.rowcount:
                self._event(
                    goal_id, "goal.monitoring", f"Monitoring {'enabled' if enabled else 'disabled'}"
                )
        return self.get_goal(goal_id)

    def update_goal(
        self, goal_id: str, *, description: str | None = None,
        resource_identity: str | None = None, expected: dict[str, Any] | None = None,
        interval_seconds: int | None = None, monitoring_enabled: bool | None = None,
        baseline_execution_id: str = "",
    ) -> dict[str, Any] | None:
        before = self.get_goal(goal_id)
        if before is None or before["archived_at"] is not None:
            return None
        now = _now()
        with self.db:
            self.db.execute(
                "UPDATE goal_contracts SET description=?,resource_identity=?,expected_json=?,"
                "interval_seconds=?,monitoring_enabled=?,updated_at=? WHERE goal_id=? AND archived_at IS NULL",
                (
                    (description if description is not None else before["description"])[:120],
                    resource_identity if resource_identity is not None else before["resource_identity"],
                    json.dumps(expected if expected is not None else before["expected"], sort_keys=True),
                    interval_seconds if interval_seconds is not None else before["interval_seconds"],
                    int(monitoring_enabled if monitoring_enabled is not None else before["monitoring_enabled"]),
                    now, goal_id,
                ),
            )
            if baseline_execution_id:
                self.db.execute(
                    "INSERT OR IGNORE INTO goal_execution_links VALUES(?,?,?,?)",
                    (goal_id, baseline_execution_id, "baseline_capture", now),
                )
            self._event(
                goal_id, "goal.updated", "Goal Contract updated",
                execution_id=baseline_execution_id,
                evidence={"baseline_capture": baseline_execution_id} if baseline_execution_id else None,
            )
        return self.get_goal(goal_id)

    def archive_goal(self, goal_id: str) -> dict[str, Any] | None:
        now = _now()
        with self.db:
            cursor = self.db.execute(
                "UPDATE goal_contracts SET state='ARCHIVED',archived_at=?,updated_at=? "
                "WHERE goal_id=? AND archived_at IS NULL", (now, now, goal_id),
            )
            if cursor.rowcount:
                self._event(goal_id, "goal.archived", "Goal archived")
        return self.get_goal(goal_id)

    def record_observation(
        self, goal_id: str, *, observer: str, target_identity: str, expected: dict[str, Any],
        observed: dict[str, Any], verdict: str, fresh_until: str, execution_id: str,
        evidence_digest: str = "",
    ) -> dict[str, Any] | None:
        now = _now()
        observation_id = uuid.uuid4().hex
        with self.db:
            cursor = self.db.execute(
                "UPDATE goal_contracts SET current_observation=?,last_observed_at=?,updated_at=?,"
                "attempts=CASE WHEN ?='VERIFIED' THEN 0 ELSE attempts END "
                "WHERE goal_id=? AND archived_at IS NULL",
                (verdict, now, now, verdict, goal_id),
            )
            if not cursor.rowcount:
                return None
            self.db.execute(
                "INSERT INTO goal_observations(observation_id,goal_id,observer,target_identity,observed_at,"
                "fresh_until,expected_json,observed_json,verdict,evidence_digest,execution_id) "
                "VALUES(?,?,?,?,?,?,?,?,?,?,?)",
                (observation_id, goal_id, observer, target_identity, now, fresh_until,
                 json.dumps(expected, sort_keys=True), json.dumps(observed, sort_keys=True),
                 verdict, evidence_digest, execution_id),
            )
            if execution_id:
                self.db.execute(
                    "INSERT OR IGNORE INTO goal_execution_links VALUES(?,?,?,?)",
                    (goal_id, execution_id, "observation", now),
                )
            self._event(
                goal_id, "goal.observed", f"Observation verdict: {verdict}",
                execution_id=execution_id, evidence={"observation_id": observation_id},
            )
        return self.get_goal(goal_id)

    def _event(
        self, goal_id: str, event_type: str, detail: str, *,
        execution_id: str = "", evidence: dict[str, Any] | None = None,
    ) -> None:
        now = _now()
        self.db.execute(
            "INSERT INTO goal_events(goal_id,event_type,occurred_at,detail,correlation_id,execution_id,evidence_json) "
            "VALUES(?,?,?,?,?,?,?)",
            (goal_id, event_type, now, detail[:500], uuid.uuid4().hex, execution_id,
             json.dumps(evidence or {}, sort_keys=True)),
        )

    def list_events(
        self, goal_id: str | None, *, limit: int = 50, offset: int = 0,
        event_type: str | None = None, project_id: str | None = None,
    ) -> list[dict[str, Any]]:
        where: list[str] = []
        args: list[Any] = []
        if goal_id:
            where.append("e.goal_id=?")
            args.append(goal_id)
        if event_type:
            where.append("e.event_type=?")
            args.append(event_type)
        if project_id:
            where.append("g.project_id=?")
            args.append(project_id)
        query = "SELECT e.* FROM goal_events e JOIN goal_contracts g USING(goal_id)"
        if where:
            query += " WHERE " + " AND ".join(where)
        query += " ORDER BY e.occurred_at DESC,e.event_id DESC LIMIT ? OFFSET ?"
        args.extend((limit, offset))
        rows = self.db.execute(query, args).fetchall()
        return [
            {**dict(row), "evidence": json.loads(row["evidence_json"])}
            for row in rows
        ]

    def list_observations(self, goal_id: str, *, limit: int = 50, offset: int = 0) -> list[dict[str, Any]]:
        rows = self.db.execute(
            "SELECT * FROM goal_observations WHERE goal_id=? ORDER BY observed_at DESC LIMIT ? OFFSET ?",
            (goal_id, limit, offset),
        ).fetchall()
        return [
            {**dict(row), "expected": json.loads(row["expected_json"]),
             "observed": json.loads(row["observed_json"])}
            for row in rows
        ]

    def close(self) -> None:
        self.db.close()
