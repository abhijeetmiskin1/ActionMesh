"""Durable MCP server configuration (schema v1) — a small store, not a second engine.

Two tables, both describing what the *local operator* configured:

* ``mcp_servers`` — a command the operator registered to launch one stdio MCP server,
  its working directory, and whether it is enabled. It holds no grant and no authority;
  it is the transcript of "this is the program I chose to launch".
* ``mcp_approvals`` — the operator's explicit decision to expose one *discovered* tool
  as a registered action, with the concrete catalog scopes and risk they named. The
  ``fingerprint`` is the tool contract (name + input schema) at the moment of approval.
  A server that later advertises a different schema for that tool no longer matches its
  approval, so the stale decision does not authorize the changed tool.

This store is deliberately tiny and follows the existing SQLite stores exactly:
``check_same_thread=False``, one re-entrant lock (``@guarded``), and the schema opened
under ``open_serialized`` so two processes opening the file do not race the migration.
It never dispatches, authorizes, or talks to a server — running a tool goes through the
one execution pipeline (:mod:`actionmesh.voiceos.mcp_provider` -> registry -> policy ->
approval -> executor).
"""

from __future__ import annotations

import hashlib
import json
import sqlite3
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from actionmesh.core.sqlite_guard import guarded, make_lock, open_serialized

#: Bump by one with each migration appended below.
SCHEMA_VERSION = 1

#: A server is either enabled (may be launched and dispatched to) or disabled.
SERVER_STATES = ("enabled", "disabled")


class McpStoreError(RuntimeError):
    """A store-level refusal (unknown server, duplicate, malformed row)."""


@dataclass(frozen=True)
class McpServerConfig:
    """One registered stdio MCP server. Data only; launching is the manager's job."""

    server_id: str
    command: str
    arguments: tuple[str, ...] = ()
    working_directory: str = ""
    enabled: bool = False
    created_at: float = 0.0
    updated_at: float = 0.0

    def as_dict(self) -> dict[str, Any]:
        return {
            "server_id": self.server_id,
            "command": self.command,
            "arguments": list(self.arguments),
            "working_directory": self.working_directory,
            "enabled": self.enabled,
            "created_at": self.created_at,
            "updated_at": self.updated_at,
        }

    @classmethod
    def from_dict(cls, raw: dict[str, Any]) -> McpServerConfig:
        return cls(
            server_id=str(raw["server_id"]),
            command=str(raw["command"]),
            arguments=tuple(str(a) for a in raw.get("arguments", []) if isinstance(a, str)),
            working_directory=str(raw.get("working_directory", "")),
            enabled=bool(raw.get("enabled", False)),
            created_at=float(raw.get("created_at", 0.0)),
            updated_at=float(raw.get("updated_at", 0.0)),
        )


@dataclass(frozen=True)
class McpApprovalRecord:
    """An operator's approval of one tool, bound to the contract they approved."""

    server_id: str
    tool_name: str
    action_name: str
    risk: str
    permissions: tuple[str, ...]
    description: str = ""
    fingerprint: str = ""
    approved_at: float = 0.0

    def as_dict(self) -> dict[str, Any]:
        return {
            "server_id": self.server_id,
            "tool_name": self.tool_name,
            "action_name": self.action_name,
            "risk": self.risk,
            "permissions": list(self.permissions),
            "description": self.description,
            "fingerprint": self.fingerprint,
            "approved_at": self.approved_at,
        }

    @classmethod
    def from_dict(cls, raw: dict[str, Any]) -> McpApprovalRecord:
        return cls(
            server_id=str(raw["server_id"]),
            tool_name=str(raw["tool_name"]),
            action_name=str(raw["action_name"]),
            risk=str(raw["risk"]),
            permissions=tuple(str(p) for p in raw.get("permissions", []) if isinstance(p, str)),
            description=str(raw.get("description", "")),
            fingerprint=str(raw.get("fingerprint", "")),
            approved_at=float(raw.get("approved_at", 0.0)),
        )


def tool_fingerprint(name: str, input_schema: dict[str, Any] | None) -> str:
    """A stable hash of a tool's *contract* (its name and declared input schema).

    Two disclosures of the same tool produce the same value; a schema change produces a
    different one. That is what lets an old approval be recognised as stale rather than
    silently authorizing whatever the server now advertises under the same name.
    """
    canonical = json.dumps(
        {"name": name, "input_schema": input_schema or {}},
        sort_keys=True,
        separators=(",", ":"),
    )
    return hashlib.sha256(canonical.encode("utf-8")).hexdigest()


def _migrate_v0_to_v1(connection: sqlite3.Connection) -> None:
    connection.execute(
        "CREATE TABLE IF NOT EXISTS mcp_servers "
        "(server_id TEXT PRIMARY KEY, command TEXT NOT NULL, state TEXT NOT NULL, "
        " created_at REAL NOT NULL, updated_at REAL NOT NULL, payload TEXT NOT NULL)"
    )
    connection.execute(
        "CREATE TABLE IF NOT EXISTS mcp_approvals "
        "(server_id TEXT NOT NULL, tool_name TEXT NOT NULL, action_name TEXT NOT NULL, "
        " risk TEXT NOT NULL, fingerprint TEXT NOT NULL, approved_at REAL NOT NULL, "
        " payload TEXT NOT NULL, PRIMARY KEY (server_id, tool_name))"
    )


MIGRATIONS: tuple[Any, ...] = (_migrate_v0_to_v1,)


class McpServerStore:
    """Durable MCP server configs and tool approvals. One connection, one lock."""

    def __init__(self, path: str | Path = ":memory:") -> None:
        self.path = str(path)
        self.connection = sqlite3.connect(self.path, check_same_thread=False, timeout=10.0)
        self._lock = make_lock()
        self._open_schema()

    def _open_schema(self) -> None:
        with open_serialized(self.connection):
            version = self._user_version()
            if version > len(MIGRATIONS):
                self.connection.close()
                raise McpStoreError(
                    f"mcp store is schema {version}; this program knows {len(MIGRATIONS)}"
                )
            for step in range(version, len(MIGRATIONS)):
                MIGRATIONS[step](self.connection)
                self._set_user_version(step + 1)
            self.connection.commit()

    def _user_version(self) -> int:
        row = self.connection.execute("PRAGMA user_version").fetchone()
        return int(row[0]) if row else 0

    def _set_user_version(self, version: int) -> None:
        if type(version) is not int or not 0 <= version <= 2147483647:
            raise ValueError(f"schema version must be a small non-negative int, got {version!r}")
        self.connection.execute(f"PRAGMA user_version={int(version)}")

    def close(self) -> None:
        self.connection.close()

    @guarded
    def schema_version(self) -> int:
        return self._user_version()

    # -- servers ----------------------------------------------------------
    @guarded
    def add_server(self, server: McpServerConfig) -> McpServerConfig:
        """Insert a new server. A duplicate ``server_id`` is refused, not overwritten."""
        cursor = self.connection.execute(
            "INSERT INTO mcp_servers (server_id, command, state, created_at, updated_at, payload) "
            "VALUES (?, ?, ?, ?, ?, ?) ON CONFLICT(server_id) DO NOTHING",
            (
                server.server_id,
                server.command,
                "enabled" if server.enabled else "disabled",
                server.created_at,
                server.updated_at,
                json.dumps(server.as_dict()),
            ),
        )
        self.connection.commit()
        if cursor.rowcount != 1:
            raise McpStoreError(f"mcp server {server.server_id!r} already exists")
        return server

    @guarded
    def replace_server(self, server: McpServerConfig) -> McpServerConfig:
        """Update a server's command/working directory in place (used to change contract)."""
        exists = self.connection.execute(
            "SELECT 1 FROM mcp_servers WHERE server_id = ?", (server.server_id,)
        ).fetchone()
        if exists is None:
            raise McpStoreError(f"mcp server {server.server_id!r} does not exist")
        self.connection.execute(
            "UPDATE mcp_servers SET command = ?, state = ?, updated_at = ?, payload = ? "
            "WHERE server_id = ?",
            (
                server.command,
                "enabled" if server.enabled else "disabled",
                server.updated_at,
                json.dumps(server.as_dict()),
                server.server_id,
            ),
        )
        self.connection.commit()
        return server

    @guarded
    def get(self, server_id: str) -> McpServerConfig | None:
        row = self.connection.execute(
            "SELECT payload FROM mcp_servers WHERE server_id = ?", (server_id,)
        ).fetchone()
        return McpServerConfig.from_dict(json.loads(row[0])) if row else None

    @guarded
    def list_servers(self) -> list[McpServerConfig]:
        rows = self.connection.execute(
            "SELECT payload FROM mcp_servers ORDER BY created_at"
        ).fetchall()
        return [McpServerConfig.from_dict(json.loads(row[0])) for row in rows]

    @guarded
    def set_enabled(self, server_id: str, enabled: bool, *, now: float) -> McpServerConfig | None:
        server = self.get(server_id)
        if server is None:
            return None
        updated = McpServerConfig(
            server_id=server.server_id,
            command=server.command,
            arguments=server.arguments,
            working_directory=server.working_directory,
            enabled=enabled,
            created_at=server.created_at,
            updated_at=now,
        )
        self.connection.execute(
            "UPDATE mcp_servers SET state = ?, updated_at = ?, payload = ? WHERE server_id = ?",
            (
                "enabled" if enabled else "disabled",
                now,
                json.dumps(updated.as_dict()),
                server_id,
            ),
        )
        self.connection.commit()
        return updated

    # -- approvals --------------------------------------------------------
    @guarded
    def save_approval(self, approval: McpApprovalRecord) -> McpApprovalRecord:
        """Record (or replace) the approval for one tool of one server."""
        self.connection.execute(
            "INSERT INTO mcp_approvals "
            "(server_id, tool_name, action_name, risk, fingerprint, approved_at, payload) "
            "VALUES (?, ?, ?, ?, ?, ?, ?) "
            "ON CONFLICT(server_id, tool_name) DO UPDATE SET "
            "action_name = excluded.action_name, risk = excluded.risk, "
            "fingerprint = excluded.fingerprint, approved_at = excluded.approved_at, "
            "payload = excluded.payload",
            (
                approval.server_id,
                approval.tool_name,
                approval.action_name,
                approval.risk,
                approval.fingerprint,
                approval.approved_at,
                json.dumps(approval.as_dict()),
            ),
        )
        self.connection.commit()
        return approval

    @guarded
    def get_approval(self, server_id: str, tool_name: str) -> McpApprovalRecord | None:
        row = self.connection.execute(
            "SELECT payload FROM mcp_approvals WHERE server_id = ? AND tool_name = ?",
            (server_id, tool_name),
        ).fetchone()
        return McpApprovalRecord.from_dict(json.loads(row[0])) if row else None

    @guarded
    def approvals_for(self, server_id: str) -> list[McpApprovalRecord]:
        rows = self.connection.execute(
            "SELECT payload FROM mcp_approvals WHERE server_id = ? ORDER BY tool_name",
            (server_id,),
        ).fetchall()
        return [McpApprovalRecord.from_dict(json.loads(row[0])) for row in rows]

    @guarded
    def remove_approval(self, server_id: str, tool_name: str) -> bool:
        cursor = self.connection.execute(
            "DELETE FROM mcp_approvals WHERE server_id = ? AND tool_name = ?",
            (server_id, tool_name),
        )
        self.connection.commit()
        return cursor.rowcount > 0


__all__ = [
    "SCHEMA_VERSION",
    "SERVER_STATES",
    "McpApprovalRecord",
    "McpServerConfig",
    "McpServerStore",
    "McpStoreError",
    "tool_fingerprint",
]
