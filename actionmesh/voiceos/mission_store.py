"""Durable missions, edges, operation journals and incidents.

Same discipline as :mod:`actionmesh.voiceos.store`: a versioned schema that can tell a
fresh database from a current one from a newer program's, and an upgrade path that only
ever adds. A mission that only exists in memory is a mission that a restart forgets, and
an autonomous workflow that forgets what it was doing is worse than one that never
started.

Two rules shape the write path:

* **Consequential transitions are transactional.** Claiming a mission, spending a repair
  attempt, and recording a dispatch all happen inside one ``BEGIN IMMEDIATE`` so two
  workers cannot both succeed. SQLite's default deferred transaction would let both read
  the same row and only discover the conflict at commit.
* **No transaction spans a slow call.** The store never holds a transaction across an
  execution, an observation or a model request. A reservation is committed before the
  work starts, so a crash leaves a durable "this was being attempted" rather than an
  open transaction that blocks everyone else.

Sensitive captured content is stored in its own column with a retention timestamp, never
in the mission payload, so a query that lists missions cannot accidentally return it.
"""

from __future__ import annotations

import json
import sqlite3
import time
from collections.abc import Callable
from pathlib import Path
from typing import Any

from actionmesh.core.sqlite_guard import guarded, make_lock, open_serialized

#: Bump by one with each migration appended below.
SCHEMA_VERSION = 4


def _migrate_v0_to_v1(connection: sqlite3.Connection) -> None:
    connection.execute(
        "CREATE TABLE IF NOT EXISTS missions "
        "(mission_id TEXT PRIMARY KEY, actor_id TEXT NOT NULL, state TEXT NOT NULL, "
        " objective TEXT NOT NULL, next_observation_at REAL, updated_at REAL NOT NULL, "
        " payload TEXT NOT NULL, readiness_wait REAL NOT NULL DEFAULT 0)"
    )
    # The scheduler's query is "due, ordered by when" — an index on exactly that keeps
    # it proportional to the due missions rather than to every mission ever created.
    connection.execute(
        "CREATE INDEX IF NOT EXISTS missions_due "
        "ON missions (state, next_observation_at)"
    )
    connection.execute(
        "CREATE TABLE IF NOT EXISTS mission_leases "
        "(mission_id TEXT PRIMARY KEY, holder TEXT NOT NULL, epoch INTEGER NOT NULL, "
        " expires_at REAL NOT NULL, acquired_at REAL NOT NULL)"
    )
    connection.execute(
        # One row per resource currently being changed. Not a lock table for history:
        # a released operation deletes its row, and an expired one is taken over.
        "CREATE TABLE IF NOT EXISTS resource_claims "
        "(resource_key TEXT PRIMARY KEY, holder TEXT NOT NULL, operation TEXT NOT NULL, "
        " mission_id TEXT NOT NULL DEFAULT '', expires_at REAL NOT NULL, "
        " acquired_at REAL NOT NULL)"
    )
    connection.execute(
        "CREATE TABLE IF NOT EXISTS resource_edges "
        "(edge_id TEXT PRIMARY KEY, source_key TEXT NOT NULL, target_key TEXT NOT NULL, "
        " kind TEXT NOT NULL, provenance TEXT NOT NULL, scope TEXT NOT NULL DEFAULT '', "
        " stale INTEGER NOT NULL DEFAULT 0, payload TEXT NOT NULL)"
    )
    connection.execute(
        "CREATE INDEX IF NOT EXISTS resource_edges_source ON resource_edges (source_key, stale)"
    )
    connection.execute(
        "CREATE INDEX IF NOT EXISTS resource_edges_target ON resource_edges (target_key, stale)"
    )
    connection.execute(
        "CREATE TABLE IF NOT EXISTS operation_journal "
        "(edge_id TEXT PRIMARY KEY, manifest_id TEXT NOT NULL, preview_id TEXT NOT NULL, "
        " state TEXT NOT NULL, scope TEXT NOT NULL DEFAULT '', device_id TEXT NOT NULL DEFAULT '', "
        " compensable INTEGER NOT NULL DEFAULT 0, expires_at REAL, payload TEXT NOT NULL)"
    )
    connection.execute(
        "CREATE INDEX IF NOT EXISTS operation_journal_manifest "
        "ON operation_journal (manifest_id, state)"
    )
    # Captured pre-operation content lives apart from the journal row: a query listing
    # operations must not be able to return a file's contents by accident, and retention
    # is enforced by deleting from this table alone.
    connection.execute(
        "CREATE TABLE IF NOT EXISTS operation_captures "
        "(manifest_id TEXT NOT NULL, path TEXT NOT NULL, content TEXT, "
        " digest TEXT NOT NULL, captured_at REAL NOT NULL, expires_at REAL, "
        " PRIMARY KEY (manifest_id, path))"
    )
    connection.execute(
        "CREATE TABLE IF NOT EXISTS incidents "
        "(incident_id TEXT PRIMARY KEY, mission_id TEXT NOT NULL, resource TEXT NOT NULL, "
        " state TEXT NOT NULL, opened_at REAL NOT NULL, payload TEXT NOT NULL)"
    )
    connection.execute(
        "CREATE INDEX IF NOT EXISTS incidents_mission ON incidents (mission_id, opened_at DESC)"
    )


def _migrate_v1_to_v2(connection: sqlite3.Connection) -> None:
    """Link a parked recovery action to the mission that proposed it.

    An approval names an ``action_id`` and nothing else. Without this table the approval
    route cannot tell a recovery from an ordinary parked action, so it cannot check
    whether the mission is still active, unexpired, un-cancelled and within budget
    before the consequential effect happens. Recording the link at the moment the action
    parks is what makes that check possible.
    """
    connection.execute(
        "CREATE TABLE IF NOT EXISTS mission_actions "
        "(action_id TEXT PRIMARY KEY, mission_id TEXT NOT NULL, proposal_digest TEXT NOT NULL, "
        " created_at REAL NOT NULL)"
    )
    connection.execute(
        "CREATE INDEX IF NOT EXISTS mission_actions_mission ON mission_actions (mission_id)"
    )


def _migrate_v2_to_v3(connection: sqlite3.Connection) -> None:
    """Bind a parked action to everything an approval must not be able to drift from.

    The link added in v2 recorded only the mission and a digest. That let the approval
    route ask "is the mission still allowed to act?" but not "is this still the
    operation that was approved?" — so a parked action could in principle be resumed
    against re-prepared arguments, and there was no durable record that the decision had
    already been taken. The columns added here are the binding: the principal, project,
    device and resource the proposal was made for, the exact parameters, and the
    decision state that makes a second approval refuse rather than dispatch again.

    ``mission_attempts`` is the other half. A recovery proposal that exists only in
    memory is forgotten by a crash at exactly the moment its effect is unconfirmed, and
    the next cycle would then repair over an effect nobody established. Persisting every
    attempt from reservation onward is what lets a restart say "this was being attempted
    and the outcome is unknown" instead of starting over.
    """
    connection.execute(
        "ALTER TABLE mission_actions ADD COLUMN action_type TEXT NOT NULL DEFAULT ''"
    )
    connection.execute(
        "ALTER TABLE mission_actions ADD COLUMN parameters TEXT NOT NULL DEFAULT '{}'"
    )
    connection.execute(
        "ALTER TABLE mission_actions ADD COLUMN actor_id TEXT NOT NULL DEFAULT ''"
    )
    connection.execute(
        "ALTER TABLE mission_actions ADD COLUMN device_id TEXT NOT NULL DEFAULT ''"
    )
    connection.execute(
        "ALTER TABLE mission_actions ADD COLUMN project_id TEXT NOT NULL DEFAULT ''"
    )
    connection.execute(
        "ALTER TABLE mission_actions ADD COLUMN resource TEXT NOT NULL DEFAULT ''"
    )
    # 'pending' until a person decides. A decided action never returns to pending, so a
    # repeated or concurrent approval finds it taken rather than dispatching twice.
    connection.execute(
        "ALTER TABLE mission_actions ADD COLUMN state TEXT NOT NULL DEFAULT 'pending'"
    )
    connection.execute("ALTER TABLE mission_actions ADD COLUMN decided_at REAL")
    connection.execute(
        "CREATE TABLE IF NOT EXISTS mission_attempts "
        "(attempt_id TEXT PRIMARY KEY, mission_id TEXT NOT NULL, state TEXT NOT NULL, "
        " action_type TEXT NOT NULL, parameters TEXT NOT NULL, proposal_digest TEXT NOT NULL, "
        " execution_id TEXT NOT NULL DEFAULT '', action_id TEXT NOT NULL DEFAULT '', "
        " before_json TEXT NOT NULL DEFAULT '{}', after_json TEXT NOT NULL DEFAULT '{}', "
        " detail TEXT NOT NULL DEFAULT '', created_at REAL NOT NULL, updated_at REAL NOT NULL, "
        " fault TEXT NOT NULL DEFAULT '', proposal_id TEXT NOT NULL DEFAULT '', "
        " incident TEXT NOT NULL DEFAULT '')"
    )
    connection.execute(
        "CREATE INDEX IF NOT EXISTS mission_attempts_mission "
        "ON mission_attempts (mission_id, created_at DESC)"
    )
    connection.execute(
        "CREATE INDEX IF NOT EXISTS mission_attempts_state ON mission_attempts (state)"
    )
    # How long a dispatched repair's own start-up grace has left. A restart that lands
    # mid-grace must keep waiting rather than reading "not healthy yet" as a violation
    # and dispatching a second repair over a service that is still coming up.
    columns = {
        str(row[1]) for row in connection.execute("PRAGMA table_info(missions)").fetchall()
    }
    if "readiness_wait" not in columns:
        connection.execute(
            "ALTER TABLE missions ADD COLUMN readiness_wait REAL NOT NULL DEFAULT 0"
        )
    # What the repair answered, and which proposal it was. Both belong on the attempt
    # because a receipt binds the fault a person was told about and the proposal they
    # approved; recovering either from the mission afterwards would let a later incident
    # be attributed to an earlier repair.
    attempt_columns = {
        str(row[1])
        for row in connection.execute("PRAGMA table_info(mission_attempts)").fetchall()
    }
    if "fault" not in attempt_columns:
        connection.execute(
            "ALTER TABLE mission_attempts ADD COLUMN fault TEXT NOT NULL DEFAULT ''"
        )
    if "proposal_id" not in attempt_columns:
        connection.execute(
            "ALTER TABLE mission_attempts ADD COLUMN proposal_id TEXT NOT NULL DEFAULT ''"
        )
    if "incident" not in attempt_columns:
        # The incident a repair answers, so a receipt binds the action to the condition a
        # person was told about rather than to a mission's whole history.
        connection.execute(
            "ALTER TABLE mission_attempts ADD COLUMN incident TEXT NOT NULL DEFAULT ''"
        )


#: The service definition a parked action was prepared against. An approval authorises
#: *one operation on one revision of one service*; if the definition is replaced while
#: the decision is pending, resuming would run a program nobody approved. Kept on both
#: the action binding (checked at the approval boundary) and the attempt (so a receipt
#: can say which definition the recovery actually repaired).
def _migrate_v3_to_v4(connection: sqlite3.Connection) -> None:
    """Bind a parked action and an attempt to the service revision they were made for.

    A managed service's definition can now change (a new revision), and an approval is a
    decision about one operation on one definition — not a licence that carries over to
    whatever the service runs next. Without a revision on the binding, approving a
    parked repair after the definition was replaced would launch a program nobody
    reviewed, under an approval given for a different one.

    Empty means "no revision was recorded" — the safe value. Such a binding cannot
    satisfy a dispatch-time revision check, so a legacy pending approval fails closed
    rather than silently passing one.
    """
    action_columns = {
        str(row[1]) for row in connection.execute("PRAGMA table_info(mission_actions)").fetchall()
    }
    if "service_id" not in action_columns:
        connection.execute(
            "ALTER TABLE mission_actions ADD COLUMN service_id TEXT NOT NULL DEFAULT ''"
        )
    if "service_revision" not in action_columns:
        connection.execute(
            "ALTER TABLE mission_actions ADD COLUMN service_revision INTEGER NOT NULL DEFAULT 0"
        )
    attempt_columns = {
        str(row[1]) for row in connection.execute("PRAGMA table_info(mission_attempts)").fetchall()
    }
    if "service_id" not in attempt_columns:
        connection.execute(
            "ALTER TABLE mission_attempts ADD COLUMN service_id TEXT NOT NULL DEFAULT ''"
        )
    if "service_revision" not in attempt_columns:
        connection.execute(
            "ALTER TABLE mission_attempts ADD COLUMN service_revision INTEGER NOT NULL DEFAULT 0"
        )


MIGRATIONS: tuple[Callable[[sqlite3.Connection], None], ...] = (
    _migrate_v0_to_v1,
    _migrate_v1_to_v2,
    _migrate_v2_to_v3,
    _migrate_v3_to_v4,
)


class SchemaError(RuntimeError):
    """The stored schema is not one this program can safely open."""


def _loads(raw: Any) -> dict[str, Any]:
    """JSON in a payload column, or an empty object when it is unreadable."""
    if not isinstance(raw, str) or not raw:
        return {}
    try:
        value = json.loads(raw)
    except ValueError:
        return {}
    return value if isinstance(value, dict) else {}


class MissionStore:
    """Durable state for persistent missions and everything they touch.

    Kept as its own store rather than added to ``VoiceOsStore`` because the two have
    different retention: a conversation is interaction history a person may clear, while
    a mission's journal is the record of what the system did to their machine. Separating
    them means clearing conversations cannot delete operational evidence.

    Both can live in the same database file — the caller decides — but neither reads the
    other's tables.
    """

    def __init__(self, path: str | Path = ":memory:") -> None:
        self.path = str(path)
        self.connection = sqlite3.connect(self.path, check_same_thread=False, timeout=10.0)
        self._lock = make_lock()
        self._open_schema()

    def _open_schema(self) -> None:
        # One unit under a database-wide write lock: a second backend process opening
        # the same file waits for the first to finish migrating rather than racing it
        # and raising ``duplicate column name``.
        with open_serialized(self.connection):
            version = self._user_version()
            if version > len(MIGRATIONS):
                self.connection.close()
                raise SchemaError(
                    f"mission store is schema {version}; this program knows {len(MIGRATIONS)}"
                )
            for step in range(version, len(MIGRATIONS)):
                MIGRATIONS[step](self.connection)
                self._set_user_version(step + 1)
            self.connection.commit()

    def _user_version(self) -> int:
        row = self.connection.execute("PRAGMA user_version").fetchone()
        return int(row[0]) if row else 0

    def _set_user_version(self, version: int) -> None:
        self.connection.execute(f"PRAGMA user_version={int(version)}")

    def close(self) -> None:
        self.connection.close()

    @guarded
    def schema_version(self) -> int:
        return self._user_version()

    # -- missions ----------------------------------------------------------
    @guarded
    def save_mission(self, mission: Any, *, next_observation_at: float | None = None) -> None:
        """Write a mission's current state.

        ``next_observation_at`` is its own column, not a field inside the payload,
        because the scheduler's query filters and orders on it — a value buried in JSON
        could only be filtered by reading every row.
        """
        payload = mission.as_dict()
        self.connection.execute(
            "INSERT INTO missions (mission_id, actor_id, state, objective, "
            " next_observation_at, updated_at, payload) VALUES (?, ?, ?, ?, ?, ?, ?) "
            "ON CONFLICT(mission_id) DO UPDATE SET actor_id=excluded.actor_id, "
            " state=excluded.state, objective=excluded.objective, "
            " next_observation_at=excluded.next_observation_at, "
            " updated_at=excluded.updated_at, payload=excluded.payload",
            (
                mission.mission_id,
                mission.actor_id,
                mission.state.value,
                mission.objective,
                next_observation_at,
                mission.updated_at,
                json.dumps(payload),
            ),
        )
        self.connection.commit()

    @guarded
    def get_mission(self, mission_id: str) -> tuple[Any, float | None] | None:
        row = self.connection.execute(
            "SELECT payload, next_observation_at FROM missions WHERE mission_id = ?",
            (mission_id,),
        ).fetchone()
        if row is None:
            return None
        from actionmesh.voiceos.continuum_mission import Mission

        return Mission.from_dict(json.loads(row[0])), row[1]

    @guarded
    def save_mission_if_current(
        self, mission: Any, *, expected_updated_at: float, next_observation_at: float | None = None,
        readiness_wait: float | None = None,
    ) -> bool:
        """Write a mission only if nobody else has saved it since it was read.

        Every cycle reads a mission, spends a repair attempt through a *separate*
        transaction, and then saves its own copy back. Without a compare here, a
        coordinator holding a pre-reservation copy writes it back after another worker
        has already advanced the mission — refunding a spent attempt, or reviving a
        state a person just cancelled. The expected ``updated_at`` is the read-side
        version; the write lands only when the stored row still carries it.
        """
        cursor = self.connection.execute(
            "UPDATE missions SET actor_id = ?, state = ?, objective = ?, "
            " next_observation_at = ?, readiness_wait = COALESCE(?, readiness_wait), "
            " updated_at = ?, payload = ? "
            "WHERE mission_id = ? AND updated_at = ?",
            (
                mission.actor_id, mission.state.value, mission.objective,
                next_observation_at, readiness_wait,
                mission.updated_at, json.dumps(mission.as_dict()),
                mission.mission_id, float(expected_updated_at),
            ),
        )
        self.connection.commit()
        return cursor.rowcount == 1

    @guarded
    def mark_readiness_deadline(self, mission_id: str, *, at: float) -> None:
        """Record when a just-dispatched repair's start-up grace expires.

        The value stored is the absolute deadline the reader compares against, so a
        restart continues the countdown rather than restarting it.
        """
        self.connection.execute(
            "UPDATE missions SET readiness_wait = ? WHERE mission_id = ?",
            (float(at), mission_id),
        )
        self.connection.commit()

    @guarded
    def readiness_wait(self, mission_id: str) -> float | None:
        """The stored start-up grace for a mission, or ``None`` when unknown."""
        row = self.connection.execute(
            "SELECT readiness_wait FROM missions WHERE mission_id = ?", (mission_id,)
        ).fetchone()
        if row is None:
            return None
        try:
            return float(row[0] or 0.0)
        except (TypeError, ValueError):
            return None

    @guarded
    def readiness_remaining(self, mission_id: str, *, now: float | None = None) -> float | None:
        """Seconds left of a just-dispatched repair's start-up grace, or ``None``.

        Stored as an absolute deadline (``readiness_wait``) rather than a duration, so a
        restart mid-grace continues the countdown instead of restarting it.

        ``now`` must be the caller's clock — the same one that wrote the deadline. This
        used to subtract wall-clock time unconditionally, so a coordinator running on an
        injected clock compared two different timescales and the grace never applied.
        """
        row = self.connection.execute(
            "SELECT readiness_wait FROM missions WHERE mission_id = ?", (mission_id,)
        ).fetchone()
        if row is None:
            return None
        try:
            deadline = float(row[0] or 0.0)
        except (TypeError, ValueError):
            return None
        current = time.time() if now is None else float(now)
        return max(0.0, deadline - current)

    @guarded
    def due_missions(self, *, now: float, limit: int = 25) -> list[tuple[Any, float | None]]:
        """Missions whose next observation is due, oldest first.

        Only states that may dispatch are returned. A paused or cancelled mission is
        filtered in SQL rather than after loading, so a large archive of finished
        missions costs nothing to skip.
        """
        from actionmesh.voiceos.continuum_mission import Mission

        rows = self.connection.execute(
            "SELECT payload, next_observation_at FROM missions "
            "WHERE next_observation_at IS NOT NULL AND next_observation_at <= ? "
            "AND state IN ('active', 'observing', 'recovering', 'verifying', "
            "'waiting_approval') "
            "ORDER BY next_observation_at ASC LIMIT ?",
            (now, limit),
        ).fetchall()
        return [(Mission.from_dict(json.loads(row[0])), row[1]) for row in rows]

    @guarded
    def list_missions(self, *, limit: int = 50, include_terminal: bool = True) -> list[Any]:
        from actionmesh.voiceos.continuum_mission import Mission

        sql = "SELECT payload FROM missions"
        if not include_terminal:
            sql += " WHERE state NOT IN ('completed', 'cancelled', 'expired')"
        sql += " ORDER BY updated_at DESC LIMIT ?"
        rows = self.connection.execute(sql, (limit,)).fetchall()
        return [Mission.from_dict(json.loads(row[0])) for row in rows]

    # -- atomic claim and budget ------------------------------------------
    @guarded
    def claim(self, mission_id: str, holder: str, *, now: float, lease_s: float) -> int | None:
        """Take the mission's lease transactionally. Returns the new epoch, or ``None``.

        ``BEGIN IMMEDIATE`` takes the write lock before reading, so two workers cannot
        both see a free lease and both write one. The careful part is the compare: a
        lease is claimable when it is absent, expired, or already ours — never when
        another live holder has it.

        The epoch increments on every acquisition, including the same holder's, so a
        stale worker that reconnects cannot reuse a number it held before.
        """
        with self.connection:
            self.connection.execute("BEGIN IMMEDIATE")
            row = self.connection.execute(
                "SELECT holder, epoch, expires_at FROM mission_leases WHERE mission_id = ?",
                (mission_id,),
            ).fetchone()
            if row is not None:
                other_holder, epoch, expires_at = row
                if other_holder != holder and expires_at > now:
                    return None
                new_epoch = int(epoch) + 1
            else:
                new_epoch = 1
            self.connection.execute(
                "INSERT INTO mission_leases (mission_id, holder, epoch, expires_at, acquired_at) "
                "VALUES (?, ?, ?, ?, ?) "
                "ON CONFLICT(mission_id) DO UPDATE SET holder=excluded.holder, "
                " epoch=excluded.epoch, expires_at=excluded.expires_at, "
                " acquired_at=excluded.acquired_at",
                (mission_id, holder, new_epoch, now + lease_s, now),
            )
        return new_epoch

    @guarded
    def holds(self, mission_id: str, holder: str, epoch: int, *, now: float) -> bool:
        """Whether ``holder`` may still write. Checked before every consequential step."""
        row = self.connection.execute(
            "SELECT holder, epoch, expires_at FROM mission_leases WHERE mission_id = ?",
            (mission_id,),
        ).fetchone()
        if row is None:
            return False
        current_holder, current_epoch, expires_at = row
        return (
            current_holder == holder
            and int(current_epoch) == epoch
            and expires_at > now
        )

    @guarded
    def release(self, mission_id: str, holder: str) -> bool:
        cursor = self.connection.execute(
            "DELETE FROM mission_leases WHERE mission_id = ? AND holder = ?",
            (mission_id, holder),
        )
        self.connection.commit()
        return cursor.rowcount > 0

    @guarded
    def abandoned(self, *, now: float) -> list[str]:
        rows = self.connection.execute(
            "SELECT mission_id FROM mission_leases WHERE expires_at <= ?", (now,)
        ).fetchall()
        return [row[0] for row in rows]

    # -- resource-level operation coordination ----------------------------
    @guarded
    def claim_resource(
        self,
        resource_key: str,
        *,
        holder: str,
        operation: str,
        mission_id: str = "",
        now: float,
        lease_s: float = 120.0,
    ) -> tuple[bool, str]:
        """Take exclusive hold of one resource for one consequential operation.

        A per-mission lease keeps two workers off the *same* mission. It says nothing
        about two different missions naming one service, nor about an autonomous repair
        racing a manual stop or a definition change — and the provider's "refuse a second
        start of a running server" is a capability check, not coordination: a stop and a
        start are both individually valid and jointly wrong.

        ``BEGIN IMMEDIATE`` before the read is what makes it atomic — the same shape the
        mission lease uses, for the same reason. ``resource_key`` must be a stable
        identity (``server:<service_id>``), never a display name.

        Returns ``(got_it, why_not)``. A held claim that is still live is the only
        refusal; an expired one is taken over, because the holder that would have
        released it is gone.
        """
        with self.connection:
            self.connection.execute("BEGIN IMMEDIATE")
            row = self.connection.execute(
                "SELECT holder, operation, mission_id, expires_at "
                "FROM resource_claims WHERE resource_key = ?",
                (resource_key,),
            ).fetchone()
            if row is not None:
                other, other_operation, other_mission, expires_at = row
                if other != holder and float(expires_at) > now:
                    where = f"mission {other_mission}" if other_mission else other
                    return False, (
                        f"{resource_key} is already being changed by {other_operation} "
                        f"for {where}; that operation must finish first"
                    )
            self.connection.execute(
                "INSERT INTO resource_claims "
                "(resource_key, holder, operation, mission_id, expires_at, acquired_at) "
                "VALUES (?, ?, ?, ?, ?, ?) "
                "ON CONFLICT(resource_key) DO UPDATE SET holder=excluded.holder, "
                " operation=excluded.operation, mission_id=excluded.mission_id, "
                " expires_at=excluded.expires_at, acquired_at=excluded.acquired_at",
                (resource_key, holder, operation, mission_id, now + max(1.0, lease_s), now),
            )
        return True, ""

    @guarded
    def holds_resource(self, resource_key: str, *, holder: str, now: float) -> bool:
        """Whether ``holder`` still has the claim — checked before the side effect."""
        row = self.connection.execute(
            "SELECT holder, expires_at FROM resource_claims WHERE resource_key = ?",
            (resource_key,),
        ).fetchone()
        if row is None:
            return False
        return str(row[0]) == holder and float(row[1]) > now

    @guarded
    def release_resource(self, resource_key: str, *, holder: str) -> bool:
        """Give the claim back. Only the holder can, so a stale worker cannot free it."""
        cursor = self.connection.execute(
            "DELETE FROM resource_claims WHERE resource_key = ? AND holder = ?",
            (resource_key, holder),
        )
        self.connection.commit()
        return cursor.rowcount > 0

    @guarded
    def resource_claims(self, *, now: float | None = None) -> list[dict[str, Any]]:
        """Every resource currently held, and by whom — for the runtime view.

        An expired claim is not "held": the holder that would have released it is gone,
        and reporting it would make a person chase a lock nobody is using.
        """
        rows = self.connection.execute(
            "SELECT resource_key, holder, operation, mission_id, expires_at, acquired_at "
            "FROM resource_claims ORDER BY acquired_at"
        ).fetchall()
        out: list[dict[str, Any]] = []
        for row in rows:
            if now is not None and float(row[4]) <= now:
                continue
            out.append({
                "resource_key": str(row[0]), "holder": str(row[1]),
                "operation": str(row[2]), "mission_id": str(row[3]),
                "expires_at": float(row[4]), "acquired_at": float(row[5]),
            })
        return out

    @guarded
    def resource_claim(self, resource_key: str) -> dict[str, Any] | None:
        """Who holds a resource right now, and for what — for a refusal a person reads."""
        row = self.connection.execute(
            "SELECT holder, operation, mission_id, expires_at, acquired_at "
            "FROM resource_claims WHERE resource_key = ?",
            (resource_key,),
        ).fetchone()
        if row is None:
            return None
        return {
            "holder": str(row[0]), "operation": str(row[1]),
            "mission_id": str(row[2]), "expires_at": float(row[3]),
            "acquired_at": float(row[4]),
        }

    @guarded
    def reserve_repair(self, mission_id: str, *, now: float) -> bool:
        """Spend one repair attempt, or refuse. Transactional so it cannot double-spend.

        Read-modify-write inside ``BEGIN IMMEDIATE``. Two coordinators racing to repair
        the same mission cannot both consume the last attempt — the second reads the
        post-decrement value and is refused.

        ``False`` covers four different situations, so the caller needs
        :meth:`reserve_repair_detail` when it wants to explain the refusal rather than
        just act on it: an unknown mission, a spent budget, a repair-forbidding policy,
        or an internal error. Reporting all of them as "the budget is spent" told a user
        their attempts were used up when the mission had never been saved.
        """
        return self.reserve_repair_detail(mission_id, now=now)[0]

    @guarded
    def reserve_repair_detail(self, mission_id: str, *, now: float) -> tuple[bool, str]:
        """As :meth:`reserve_repair`, but says why a refusal is a refusal."""
        from actionmesh.voiceos.continuum_mission import (
            Mission,
            TransitionError,
            begin_repair,
        )

        with self.connection:
            self.connection.execute("BEGIN IMMEDIATE")
            row = self.connection.execute(
                "SELECT payload FROM missions WHERE mission_id = ?", (mission_id,)
            ).fetchone()
            if row is None:
                return False, f"mission {mission_id!r} is not stored, so no attempt can be reserved"
            mission = Mission.from_dict(json.loads(row[0]))
            # The stored mission, not the caller's copy, decides whether this may run. A
            # person may have cancelled, paused or blocked it while the attempt was
            # deciding; reserving against a stale object would dispatch a repair for a
            # mission that has since stopped. Only the states that *forbid* new work are
            # refused here — which lifecycle step the caller reached is its own business,
            # and asserting one would break callers that reserve from a different state.
            if mission.state.terminal or not mission.state.may_dispatch:
                return False, (
                    f"the mission is {mission.state.value}, so it may not initiate this repair"
                )
            if mission.expires_at is not None and now >= mission.expires_at:
                return False, "the mission has expired, so it may not initiate this repair"
            try:
                begin_repair(mission, now=now)
            except TransitionError as exc:
                # The lifecycle refuses it: budget spent, or a policy that may not repair.
                return False, str(exc)
            except Exception as exc:
                return False, f"the attempt could not be reserved: {type(exc).__name__}"
            self.connection.execute(
                "UPDATE missions SET payload = ?, updated_at = ? WHERE mission_id = ?",
                (json.dumps(mission.as_dict()), mission.updated_at, mission_id),
            )
        return True, ""

    @guarded
    def refund_repair(self, mission_id: str, *, now: float) -> bool:
        """Give back a reservation whose dispatch never happened.

        Only correct when no external effect occurred — a repair that lost a resource
        claim, for instance. It decrements the *stored* count inside its transaction, so
        a stale caller cannot use it to refund more than was ever spent, and it never
        goes below zero: an attempt that was not made cannot be un-made twice.
        """
        from actionmesh.voiceos.continuum_mission import Mission

        with self.connection:
            self.connection.execute("BEGIN IMMEDIATE")
            row = self.connection.execute(
                "SELECT payload FROM missions WHERE mission_id = ?", (mission_id,)
            ).fetchone()
            if row is None:
                return False
            mission = Mission.from_dict(json.loads(row[0]))
            if mission.repairs <= 0:
                return False
            mission.repairs -= 1
            mission.updated_at = now
            self.connection.execute(
                "UPDATE missions SET payload = ?, updated_at = ? WHERE mission_id = ?",
                (json.dumps(mission.as_dict()), now, mission_id),
            )
        return True

    # -- mission actions ---------------------------------------------------
    @guarded
    def link_action(
        self,
        action_id: str,
        mission_id: str,
        digest: str,
        *,
        now: float,
        action_type: str = "",
        parameters: dict[str, Any] | None = None,
        actor_id: str = "",
        device_id: str = "",
        project_id: str = "",
        resource: str = "",
        service_id: str = "",
        service_revision: int = 0,
    ) -> None:
        """Record that ``action_id`` would perform ``mission_id``'s proposal.

        Everything an approval must remain bound to is written here, at the moment the
        action parks: "restart the api" for a different resource, a different device or a
        different principal is a different approval even if the action type matches.
        Only the *pending* state is written, so re-linking an action that a person has
        already decided cannot quietly reopen it.
        """
        self.connection.execute(
            "INSERT INTO mission_actions (action_id, mission_id, proposal_digest, created_at, "
            " action_type, parameters, actor_id, device_id, project_id, resource, state, "
            " service_id, service_revision) "
            "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, 'pending', ?, ?) "
            "ON CONFLICT(action_id) DO UPDATE SET "
            " mission_id=excluded.mission_id, proposal_digest=excluded.proposal_digest, "
            " action_type=excluded.action_type, parameters=excluded.parameters, "
            " actor_id=excluded.actor_id, device_id=excluded.device_id, "
            " project_id=excluded.project_id, resource=excluded.resource, "
            " service_id=excluded.service_id, service_revision=excluded.service_revision "
            " WHERE mission_actions.state = 'pending'",
            (
                action_id, mission_id, digest, now, action_type,
                json.dumps(parameters or {}, sort_keys=True, default=str),
                actor_id, device_id, project_id, resource,
                service_id, int(service_revision or 0),
            ),
        )
        self.connection.commit()

    @guarded
    def mission_for_action(self, action_id: str) -> tuple[str, str] | None:
        """The mission and proposal digest behind a parked action, or ``None``."""
        row = self.connection.execute(
            "SELECT mission_id, proposal_digest FROM mission_actions WHERE action_id = ?",
            (action_id,),
        ).fetchone()
        return (str(row[0]), str(row[1])) if row else None

    @guarded
    def action_binding(self, action_id: str) -> dict[str, Any] | None:
        """Everything the parked action was bound to, for a dispatch-boundary check."""
        row = self.connection.execute(
            "SELECT mission_id, proposal_digest, action_type, parameters, actor_id, "
            " device_id, project_id, resource, state, decided_at, service_id, service_revision "
            "FROM mission_actions WHERE action_id = ?",
            (action_id,),
        ).fetchone()
        if row is None:
            return None
        try:
            parameters = json.loads(row[3]) if row[3] else {}
        except ValueError:
            parameters = {}
        return {
            "action_id": str(action_id),
            "mission_id": str(row[0]),
            "proposal_digest": str(row[1]),
            "action_type": str(row[2]),
            "parameters": parameters if isinstance(parameters, dict) else {},
            "actor_id": str(row[4]),
            "device_id": str(row[5]),
            "project_id": str(row[6]),
            "resource": str(row[7]),
            "state": str(row[8]),
            "decided_at": row[9],
            "service_id": str(row[10] or ""),
            "service_revision": int(row[11] or 0),
        }

    @guarded
    def claim_action_decision(
        self, action_id: str, *, decision: str, now: float
    ) -> tuple[bool, str]:
        """Take the one decision this action may receive. Atomic and one-shot.

        ``BEGIN IMMEDIATE`` before the read is the whole point: two approval requests
        arriving at once both see ``pending`` under a deferred transaction and both
        dispatch, which is a repair performed twice for one approval. The first claim
        flips the row; the second reads a decided action and is refused.
        """
        with self.connection:
            self.connection.execute("BEGIN IMMEDIATE")
            row = self.connection.execute(
                "SELECT state FROM mission_actions WHERE action_id = ?", (action_id,)
            ).fetchone()
            if row is None:
                return False, "this action is not bound to a mission"
            if str(row[0]) != "pending":
                return False, f"this action was already decided ({row[0]})"
            cursor = self.connection.execute(
                "UPDATE mission_actions SET state = ?, decided_at = ? "
                "WHERE action_id = ? AND state = 'pending'",
                (decision, now, action_id),
            )
            if cursor.rowcount != 1:  # pragma: no cover - lost race inside the lock
                return False, "this action was already decided"
        return True, ""

    @guarded
    def refuse_action_decision(self, action_id: str, *, now: float) -> None:
        """Close a claimed action that may not run, keeping it closed.

        The parked execution is dropped at the same time, so the approval cannot be
        re-offered. Leaving the binding `pending` would advertise an approval whose
        execution no longer exists; putting it back to `pending` while something did
        exist would let a later approval try again against state that already refused.
        A decision was attempted and refused, and that is what the row now says.
        """
        self.connection.execute(
            "UPDATE mission_actions SET state = 'refused', decided_at = ? "
            "WHERE action_id = ? AND state IN ('pending', 'approved', 'rejected')",
            (now, action_id),
        )
        self.connection.commit()

    @guarded
    def release_action_decision(self, action_id: str, *, now: float) -> None:
        """Put a decided action back, when the resume it authorised did not happen.

        Only used when the mission refused the resume *after* the decision was claimed:
        refusing to resume and then leaving the action decided would consume an approval
        that produced no effect.
        """
        self.connection.execute(
            "UPDATE mission_actions SET state = 'pending', decided_at = NULL "
            "WHERE action_id = ? AND state IN ('approved', 'rejected')",
            (action_id,),
        )
        self.connection.commit()

    @guarded
    def pending_actions_for(self, mission_id: str) -> list[str]:
        """Action ids bound to ``mission_id`` that no person has decided yet.

        Cancelling a mission has to reach these: an approval that arrives afterwards
        must find nothing to resume, or the cancel would be a label rather than a stop.
        """
        rows = self.connection.execute(
            "SELECT action_id FROM mission_actions WHERE mission_id = ? AND state = 'pending'",
            (mission_id,),
        ).fetchall()
        return [str(row[0]) for row in rows]

    @guarded
    def cancel_action(self, action_id: str, *, now: float, detail: str = "") -> bool:
        """Close a pending action without a decision, so no approval can resume it."""
        with self.connection:
            self.connection.execute("BEGIN IMMEDIATE")
            cursor = self.connection.execute(
                "UPDATE mission_actions SET state = 'cancelled', decided_at = ? "
                "WHERE action_id = ? AND state = 'pending'",
                (now, action_id),
            )
        return cursor.rowcount == 1

    @guarded
    def forget_action(self, action_id: str) -> None:
        self.connection.execute("DELETE FROM mission_actions WHERE action_id = ?", (action_id,))
        self.connection.commit()

    # -- recovery attempts -------------------------------------------------
    @guarded
    def save_attempt(self, attempt: Any) -> None:
        """Persist one recovery attempt as it moves through the pipeline.

        Written from the reservation onward — before the effect, not after — so a crash
        leaves "this was being attempted" rather than no trace of it. Never contains
        captured content: parameters are the capability's own arguments, which the
        registry already accepted.
        """
        payload = attempt.as_dict() if hasattr(attempt, "as_dict") else dict(attempt)
        proposal = payload.get("proposal") or {}
        self.connection.execute(
            "INSERT INTO mission_attempts (attempt_id, mission_id, state, action_type, "
            " parameters, proposal_digest, execution_id, action_id, before_json, after_json, "
            " detail, created_at, updated_at, fault, proposal_id, incident, "
            " service_id, service_revision) "
            "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?) "
            "ON CONFLICT(attempt_id) DO UPDATE SET state=excluded.state, "
            " execution_id=excluded.execution_id, action_id=excluded.action_id, "
            " after_json=excluded.after_json, detail=excluded.detail, "
            " updated_at=excluded.updated_at",
            (
                str(payload.get("attempt_id") or ""),
                str(payload.get("mission_id") or proposal.get("mission_id") or ""),
                str(payload.get("state") or ""),
                str(proposal.get("action_type") or ""),
                json.dumps(proposal.get("parameters") or {}, sort_keys=True, default=str),
                str(proposal.get("digest") or ""),
                str(payload.get("execution_id") or ""),
                str(payload.get("action_id") or ""),
                json.dumps(payload.get("before") or {}, sort_keys=True, default=str),
                json.dumps(payload.get("after") or {}, sort_keys=True, default=str),
                str(payload.get("detail") or ""),
                float(payload.get("created_at") or 0.0),
                float(payload.get("updated_at") or 0.0),
                str(proposal.get("fault") or ""),
                str(proposal.get("proposal_id") or ""),
                str(proposal.get("incident") or ""),
                str(proposal.get("service_id") or ""),
                int(proposal.get("service_revision") or 0),
            ),
        )
        self.connection.commit()

    @guarded
    def unresolved_attempts(self) -> list[dict[str, Any]]:
        """Attempts a restart inherited with an unknown outcome.

        A dispatched or reserved attempt whose record still says in-flight is exactly
        the case the design forbids replaying: the effect may have happened. The
        reconciler re-observes the resource instead of re-dispatching.
        """
        rows = self.connection.execute(
            "SELECT attempt_id, mission_id, state, action_type, execution_id, action_id, "
            " detail, created_at, incident FROM mission_attempts WHERE state IN "
            "('reserved', 'dispatching', 'dispatched', 'verifying', 'waiting_approval') "
            "ORDER BY created_at"
        ).fetchall()
        return [
            {
                "attempt_id": row[0], "mission_id": row[1], "state": row[2],
                "action_type": row[3], "execution_id": row[4], "action_id": row[5],
                "detail": row[6], "created_at": row[7],
                # Which incident this repair answers, so settling it can update the
                # timeline a person reads rather than only the attempt row.
                "incident": row[8] or "",
            }
            for row in rows
        ]

    @guarded
    def settle_attempt(
        self, attempt_id: str, *, state: str, detail: str, now: float,
        after: dict[str, Any] | None = None,
    ) -> None:
        """Close an attempt, optionally recording the observation that judged it.

        ``after`` is what makes a recovery receipt bindable: a receipt is refused when it
        has no after-observation, precisely so it can never claim a reading that did not
        happen. Storing the observation here is how the reading that did happen becomes
        attachable to the attempt rather than only to the mission.
        """
        if after is not None:
            self.connection.execute(
                "UPDATE mission_attempts SET state = ?, detail = ?, updated_at = ?, "
                " after_json = ? WHERE attempt_id = ?",
                (state, detail, now, json.dumps(after, sort_keys=True, default=str), attempt_id),
            )
        else:
            self.connection.execute(
                "UPDATE mission_attempts SET state = ?, detail = ?, updated_at = ? "
                "WHERE attempt_id = ?",
                (state, detail, now, attempt_id),
            )
        self.connection.commit()

    @guarded
    def settle_attempt_for_action(self, action_id: str, *, state: str, detail: str,
                                  now: float) -> str:
        """Close the attempt behind a parked action, once that action has run.

        Returns the attempt's mission id (empty when there was none), because the caller
        needs it to re-observe the resource the resumed repair was for. Without this the
        attempt would stay ``waiting_approval`` forever and a receipt could never bind
        the approval to an outcome.
        """
        row = self.connection.execute(
            "SELECT attempt_id, mission_id FROM mission_attempts "
            "WHERE action_id = ? AND state = 'waiting_approval' "
            "ORDER BY created_at DESC LIMIT 1",
            (action_id,),
        ).fetchone()
        if row is None:
            return ""
        self.connection.execute(
            "UPDATE mission_attempts SET state = ?, detail = ?, updated_at = ? "
            "WHERE attempt_id = ?",
            (state, detail, now, row[0]),
        )
        self.connection.commit()
        return str(row[1])

    @guarded
    def attempts_for(self, mission_id: str, *, limit: int = 20) -> list[dict[str, Any]]:
        """The mission's attempts, newest first — the record a receipt is built from."""
        rows = self.connection.execute(
            "SELECT attempt_id, state, action_type, parameters, proposal_digest, execution_id, "
            " action_id, before_json, after_json, detail, created_at, updated_at, fault, "
            " proposal_id, incident, service_id, service_revision "
            "FROM mission_attempts WHERE mission_id = ? ORDER BY created_at DESC LIMIT ?",
            (mission_id, limit),
        ).fetchall()
        out: list[dict[str, Any]] = []
        for row in rows:
            try:
                parameters = json.loads(row[3]) if row[3] else {}
            except ValueError:
                parameters = {}
            out.append({
                "attempt_id": row[0], "state": row[1], "action_type": row[2],
                "parameters": parameters, "proposal_digest": row[4],
                "execution_id": row[5], "action_id": row[6],
                "before": _loads(row[7]), "after": _loads(row[8]),
                "detail": row[9], "created_at": row[10], "updated_at": row[11],
                "fault": row[12] or "", "proposal_id": row[13] or "", "incident": row[14] or "",
                # Which definition the repair was prepared against, so a reader — and
                # a receipt — can say what the recovery actually repaired.
                "service_id": row[15] or "", "service_revision": int(row[16] or 0),
            })
        return out

    # -- resource edges ----------------------------------------------------
    @guarded
    def save_edge(self, edge: Any) -> None:
        self.connection.execute(
            "INSERT INTO resource_edges (edge_id, source_key, target_key, kind, provenance, "
            " scope, stale, payload) VALUES (?, ?, ?, ?, ?, ?, ?, ?) "
            "ON CONFLICT(edge_id) DO UPDATE SET stale=excluded.stale, payload=excluded.payload",
            (
                edge.edge_id,
                edge.source.key(),
                edge.target.key(),
                edge.kind.value,
                edge.provenance.value,
                edge.target.scope or edge.source.scope,
                1 if edge.stale else 0,
                json.dumps(edge.as_dict()),
            ),
        )
        self.connection.commit()

    @guarded
    def edges_from(self, source_key: str, *, include_stale: bool = False) -> list[dict[str, Any]]:
        sql = "SELECT payload FROM resource_edges WHERE source_key = ?"
        if not include_stale:
            sql += " AND stale = 0"
        rows = self.connection.execute(sql, (source_key,)).fetchall()
        return [json.loads(row[0]) for row in rows]

    @guarded
    def load_edges(self, *, include_stale: bool = True) -> list[dict[str, Any]]:
        sql = "SELECT payload FROM resource_edges"
        if not include_stale:
            sql += " WHERE stale = 0"
        rows = self.connection.execute(sql).fetchall()
        return [json.loads(row[0]) for row in rows]

    # -- operation journal -------------------------------------------------
    @guarded
    def save_operation(self, entry: Any, *, scope: str = "", device_id: str = "",
                       expires_at: float | None = None, preview_id: str = "") -> None:
        operation = getattr(entry, "operation", {}) or {}
        # Keyed by the operation's own id when it has one, so two operations on the same
        # path in one manifest do not overwrite each other's record. The path-keyed form
        # is the fallback for a row written before operation ids existed.
        key = str(operation.get("operation_id") or operation.get("path", ""))
        self.connection.execute(
            "INSERT INTO operation_journal (edge_id, manifest_id, preview_id, state, scope, "
            " device_id, compensable, expires_at, payload) "
            "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?) "
            "ON CONFLICT(edge_id) DO UPDATE SET state=excluded.state, payload=excluded.payload",
            (
                f"{entry.manifest_id}:{key}",
                entry.manifest_id,
                preview_id or str(operation.get("preview_id") or ""),
                entry.state,
                scope,
                device_id,
                1 if entry.compensable else 0,
                expires_at,
                json.dumps(entry.as_dict()),
            ),
        )
        self.connection.commit()

    @guarded
    def settle_operation(self, edge_id: str, *, state: str, after_digest: str,
                         now: float) -> bool:
        """Record what an operation actually produced, once it has been observed.

        The payload is rewritten as well as the state column, because every reader of an
        operation needs the after-digest and it lives in the payload. An operation whose
        result was never observed is settled as ``uncertain`` by the caller — this method
        records what it is told and never invents a digest.
        """
        row = self.connection.execute(
            "SELECT payload FROM operation_journal WHERE edge_id = ?", (edge_id,)
        ).fetchone()
        if row is None:
            return False
        try:
            payload = json.loads(row[0])
        except ValueError:
            payload = {}
        operation = payload.get("operation") or {}
        if after_digest:
            operation["after_digest"] = after_digest
        payload["operation"] = operation
        payload["state"] = state
        payload["settled_at"] = now
        self.connection.execute(
            "UPDATE operation_journal SET state = ?, payload = ? WHERE edge_id = ?",
            (state, json.dumps(payload), edge_id),
        )
        self.connection.commit()
        return True

    @guarded
    def operations_for(self, manifest_id: str) -> list[dict[str, Any]]:
        rows = self.connection.execute(
            "SELECT payload FROM operation_journal WHERE manifest_id = ? ORDER BY edge_id",
            (manifest_id,),
        ).fetchall()
        return [json.loads(row[0]) for row in rows]

    @guarded
    def uncertain_operations(self) -> list[dict[str, Any]]:
        """Operations whose effect may or may not have happened.

        These are what a reconciler looks at after a crash. They are never retried
        blindly; the caller re-reads the resource to find out what actually happened.
        """
        rows = self.connection.execute(
            "SELECT payload FROM operation_journal WHERE state IN "
            "('dispatching', 'dispatched', 'observing', 'interrupted', 'uncertain')"
        ).fetchall()
        return [json.loads(row[0]) for row in rows]

    @guarded
    def save_capture(self, manifest_id: str, path: str, *, content: str, digest: str,
                     now: float, retention_s: float | None = None) -> None:
        """Store captured pre-operation content, with its own retention window.

        Kept in its own table so a listing endpoint cannot return a file's contents by
        accident, and so retention can be enforced by deleting from one place.
        """
        self.connection.execute(
            "INSERT INTO operation_captures (manifest_id, path, content, digest, "
            " captured_at, expires_at) VALUES (?, ?, ?, ?, ?, ?) "
            "ON CONFLICT(manifest_id, path) DO UPDATE SET content=excluded.content, "
            " digest=excluded.digest, captured_at=excluded.captured_at, "
            " expires_at=excluded.expires_at",
            (manifest_id, path, content, digest, now,
             (now + retention_s) if retention_s else None),
        )
        self.connection.commit()

    @guarded
    def get_capture(self, manifest_id: str, path: str) -> dict[str, Any] | None:
        row = self.connection.execute(
            "SELECT content, digest, captured_at, expires_at FROM operation_captures "
            "WHERE manifest_id = ? AND path = ?",
            (manifest_id, path),
        ).fetchone()
        if row is None:
            return None
        return {"content": row[0], "digest": row[1], "captured_at": row[2], "expires_at": row[3]}

    @guarded
    def purge_expired_captures(self, *, now: float) -> int:
        cursor = self.connection.execute(
            "DELETE FROM operation_captures WHERE expires_at IS NOT NULL AND expires_at <= ?",
            (now,),
        )
        self.connection.commit()
        return cursor.rowcount

    # -- incidents ---------------------------------------------------------
    @guarded
    def save_incident(self, incident: Any, *, mission_id: str = "", state: str = "open") -> None:
        self.connection.execute(
            "INSERT INTO incidents (incident_id, mission_id, resource, state, opened_at, payload) "
            "VALUES (?, ?, ?, ?, ?, ?) "
            "ON CONFLICT(incident_id) DO UPDATE SET state=excluded.state, payload=excluded.payload",
            (
                incident.incident_id,
                mission_id or getattr(incident, "mission_id", ""),
                incident.resource,
                state,
                incident.at,
                json.dumps(incident.as_dict()),
            ),
        )
        self.connection.commit()

    @guarded
    def record_incident_outcome(
        self,
        incident_id: str,
        *,
        attempt_id: str,
        state: str,
        execution_id: str = "",
        action_id: str = "",
        detail: str = "",
        after: dict[str, Any] | None = None,
        now: float = 0.0,
    ) -> bool:
        """Record what became of the repair that answered this incident.

        The incident already holds the failure and the diagnosis. This adds the other
        half — proposed, dispatched, approved, verified — so the timeline a person reads
        is the whole story rather than its first chapter.

        Deliberately does **not** touch ``conclusion``: a repair that worked does not
        prove the diagnosis was right, and rewriting it would turn a lucky fix into a
        false certainty. False when the incident is not stored, so the caller can say so.
        """
        row = self.connection.execute(
            "SELECT payload FROM incidents WHERE incident_id = ?", (incident_id,)
        ).fetchone()
        if row is None:
            return False
        try:
            payload = json.loads(row[0])
        except ValueError:
            return False
        if not isinstance(payload, dict):
            return False
        payload["recovery"] = {
            "attempt_id": str(attempt_id),
            "state": str(state),
            "execution_id": str(execution_id),
            "action_id": str(action_id),
            "detail": str(detail),
            "after_verdict": str((after or {}).get("verdict") or ""),
            "recorded_at": float(now),
        }
        # The resolution is only claimed when the repair's own after-observation said
        # the condition holds. Anything else leaves the incident open for a person.
        history = list(payload.get("recovery_history") or [])
        history.append(payload["recovery"])
        payload["recovery_history"] = history[-10:]
        self.connection.execute(
            "UPDATE incidents SET payload = ? WHERE incident_id = ?",
            (json.dumps(payload, default=str), incident_id),
        )
        self.connection.commit()
        return True

    @guarded
    def incidents_for(self, mission_id: str, *, limit: int = 20) -> list[dict[str, Any]]:
        rows = self.connection.execute(
            "SELECT payload FROM incidents WHERE mission_id = ? "
            "ORDER BY opened_at DESC LIMIT ?",
            (mission_id, limit),
        ).fetchall()
        return [json.loads(row[0]) for row in rows]

    @guarded
    def active_incident(self, mission_id: str, resource: str) -> dict[str, Any] | None:
        """The open incident for a resource, so a continuing failure is one incident.

        Without this, a service that stays down for an hour produces sixty incidents
        for one condition, and the timeline becomes unreadable.
        """
        row = self.connection.execute(
            "SELECT payload FROM incidents WHERE mission_id = ? AND resource = ? "
            "AND state IN ('open', 'investigating', 'waiting_approval', 'recovering') "
            "ORDER BY opened_at DESC LIMIT 1",
            (mission_id, resource),
        ).fetchone()
        return json.loads(row[0]) if row else None


def cleanup_expired(store: MissionStore, *, now: float | None = None) -> int:
    """Delete expired captures. Called at startup so a long-idle store shrinks."""
    return store.purge_expired_captures(now=now if now is not None else time.time())


__all__ = [
    "MIGRATIONS",
    "SCHEMA_VERSION",
    "MissionStore",
    "SchemaError",
    "cleanup_expired",
]
