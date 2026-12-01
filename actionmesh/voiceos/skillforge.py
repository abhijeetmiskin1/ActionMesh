"""SkillForge — governed, versioned wrappers over a workflow graph.

A *skill* is what a person or a model saves so the same little workflow can be run
again without retyping it. It is **not** an execution engine, a second approval
system, or a grant. It is a named, versioned description of an action graph — the
same :class:`~actionmesh.protocol.models.ActionGraph` the ``/execute`` route already
accepts — plus the metadata that makes it reviewable before it runs.

Three properties are structural rather than procedural, and they are the whole
reason this module is small:

* **A skill describes; the pipeline decides.** :meth:`Skill.forge_graph` rebuilds the
  stored graph, and the caller hands it to the *existing* executor through
  ``_validated_graph`` + ``engine.execute``. Nothing here dispatches a provider call,
  evaluates a policy, or resumes a parked action.
* **A skill carries no authority.** It has no field for a grant, an approval, a
  credential or a policy. ``declared_capabilities`` is a *request expression* — the
  capability names the author says the skill means to use — checked against the
  registry so an invented capability is refused, but never consulted as a decision.
  The :class:`~actionmesh.core.permissions.PolicyEngine` still judges every action,
  under the actor's *real* consents, and risk is ``max(action, definition)`` exactly
  as before. ``declared_risk`` can never lower what the graph actually carries; it is
  only ever recorded and reported alongside the authoritative risk.
* **A skill is inert until activated, and an activation is a decision about one
  version.** Imported or generated skills are untrusted, so a create is *validated*
  first (schema, every action type registered, the graph structurally sound) and
  stored disabled. Activating records a per-version activation; a later
  :meth:`SkillStore.bump_version` stores a new version whose changed behaviour no
  old activation can authorize, because the check is keyed to
  ``(skill_id, version)``.
"""

from __future__ import annotations

import json
import sqlite3
import time
import uuid
from collections.abc import Callable
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from actionmesh.core.graph.errors import GraphError
from actionmesh.core.graph.serialization import graph_from_dict, graph_to_dict
from actionmesh.core.registry.registry import ActionRegistry
from actionmesh.core.sqlite_guard import guarded, make_lock, open_serialized
from actionmesh.protocol.models import ActionGraph, RiskLevel

#: Bump by one with each migration appended below.
SCHEMA_VERSION = 1

#: States a skill version can be in. ``stored`` is inert (created and validated but
#: never activated); ``active`` may be run; ``disabled`` is paused; ``revoked`` is
#: permanently refused. Only ``active`` is runnable, and revoking is terminal.
SKILL_STATES = ("stored", "active", "disabled", "revoked")

#: The fields a create/validate request may carry and nothing else. An unknown field
#: is refused rather than ignored: a caller that wrote ``grants`` deserves to be told
#: the skill model has no such column, not to have it silently dropped and believe it
#: took effect.
ALLOWED_CREATE_FIELDS = frozenset(
    {
        "name",
        "description",
        "source",
        "input_schema",
        "capabilities",
        "resource_scope",
        "risk",
        "graph",
        "verification",
        "compensable",
        "skill_id",
    }
)

#: Fields that would make a skill define its own authority, refused with a specific
#: message so the refusal teaches rather than merely rejects.
AUTHORITY_FIELDS = ("grants", "permissions", "allow_high_risk", "policy", "approved")


class SkillError(ValueError):
    """A skill request, or a stored skill, is malformed or may not run."""


class SchemaError(RuntimeError):
    """The stored schema is not one this program can safely open."""


def _new_skill_id() -> str:
    return f"skill_{uuid.uuid4().hex[:12]}"


def _risk(value: Any, path: str = "risk") -> RiskLevel:
    if isinstance(value, RiskLevel):
        return value
    try:
        return RiskLevel(str(value))
    except ValueError as exc:
        raise SkillError(f"{path} is not a known risk level: {value!r}") from exc


def _str_list(value: Any, path: str) -> list[str]:
    if value is None:
        return []
    if not isinstance(value, list) or not all(isinstance(item, str) for item in value):
        raise SkillError(f"{path} must be a list of strings")
    return [item for item in value if item.strip()]


@dataclass
class Skill:
    """A governed, versioned wrapper over an action graph.

    Deliberately a plain dataclass of *description* fields. It has no executor
    reference, no grant, no approval and no policy; running it is the caller's job,
    through the same ``engine.execute`` every other action uses.
    """

    skill_id: str
    name: str
    version: int
    description: str = ""
    #: Where the skill came from — ``operator``, ``model``, ``import``. Provenance,
    #: not trust: every source is validated identically and every source is inert
    #: until activated.
    source: str = "operator"
    #: The declared input names this skill expects, for a reviewer and for a future
    #: argument-substitution layer. Declaring one requests nothing.
    input_schema: dict[str, Any] = field(default_factory=dict)
    #: The capability names the author *requests*. Checked against the registry so an
    #: invented capability is refused, but never treated as a decision: the policy
    #: engine re-derives every requirement from the registry for each action.
    declared_capabilities: list[str] = field(default_factory=list)
    resource_scope: str = ""
    #: The author's own risk claim. Recorded and reported; never able to lower the
    #: authoritative ``max(action, definition)`` risk the pipeline computes.
    declared_risk: RiskLevel = RiskLevel.LOW
    #: The workflow, in the existing :class:`ActionGraph` shape.
    graph: dict[str, Any] = field(default_factory=dict)
    #: How a human would confirm this skill did what it says — a note, never a claim
    #: of verification. The executor still does not certify itself.
    verification_note: str = ""
    #: Whether the author believes the graph has a rollback path. Advisory only.
    compensable: bool = False
    state: str = "stored"
    #: The version an activation applies to. ``0`` means "never activated". This is
    #: what makes a stale activation ineligible against a newer version.
    activated_version: int = 0
    created_at: float = 0.0
    updated_at: float = 0.0

    def as_dict(self) -> dict[str, Any]:
        return {
            "skill_id": self.skill_id,
            "name": self.name,
            "version": self.version,
            "description": self.description,
            "source": self.source,
            "input_schema": dict(self.input_schema),
            "declared_capabilities": list(self.declared_capabilities),
            "resource_scope": self.resource_scope,
            "declared_risk": self.declared_risk.value,
            "graph": dict(self.graph),
            "verification_note": self.verification_note,
            "compensable": bool(self.compensable),
            "state": self.state,
            "activated_version": self.activated_version,
            "created_at": self.created_at,
            "updated_at": self.updated_at,
        }

    @classmethod
    def from_dict(cls, raw: dict[str, Any]) -> Skill:
        return cls(
            skill_id=str(raw.get("skill_id") or ""),
            name=str(raw.get("name") or ""),
            version=int(raw.get("version") or 1),
            description=str(raw.get("description") or ""),
            source=str(raw.get("source") or "operator"),
            input_schema=dict(raw.get("input_schema") or {}),
            declared_capabilities=[str(c) for c in raw.get("declared_capabilities") or []],
            resource_scope=str(raw.get("resource_scope") or ""),
            declared_risk=_risk(raw.get("declared_risk", RiskLevel.LOW.value)),
            graph=dict(raw.get("graph") or {}),
            verification_note=str(raw.get("verification_note") or ""),
            compensable=bool(raw.get("compensable") or False),
            state=str(raw.get("state") or "stored"),
            activated_version=int(raw.get("activated_version") or 0),
            created_at=float(raw.get("created_at") or 0.0),
            updated_at=float(raw.get("updated_at") or 0.0),
        )

    # -- validation (untrusted input) --------------------------------------
    def forge_graph(self) -> ActionGraph:
        """Rebuild the stored workflow as a fresh :class:`ActionGraph`.

        A new object each call: the graph the executor runs must not be the one the
        store handed out, so a mutation downstream cannot rewrite the stored skill.
        Structure is validated here; authorization is *not* — the executor does that.
        """
        if not self.graph:
            raise SkillError(f"skill {self.skill_id!r} has no workflow graph")
        try:
            return graph_from_dict(self.graph)
        except GraphError as exc:
            raise SkillError(f"stored workflow is not a valid graph: {exc}") from exc


def validate_skill_request(
    payload: dict[str, Any],
    registry: ActionRegistry,
    *,
    base_version: int = 1,
    now: float | None = None,
) -> Skill:
    """Validate an untrusted create/version-bump body into an inert ``Skill``.

    Everything a skill could use to grant itself authority is refused explicitly;
    unknown fields are refused; every action type in the graph must be a registered
    capability, so a model that invents ``files.nuke`` cannot store a skill that would
    only fail at run time. The returned skill is ``state="stored"`` — inert until a
    separate activation.
    """
    if not isinstance(payload, dict):
        raise SkillError("skill body must be an object")
    for forbidden in AUTHORITY_FIELDS:
        if forbidden in payload:
            raise SkillError(
                f"a skill cannot carry {forbidden!r}; authority comes from consents "
                "and the policy engine decides each action"
            )
    unknown = set(payload) - ALLOWED_CREATE_FIELDS
    if unknown:
        raise SkillError(f"unknown skill field(s): {sorted(unknown)}")

    name = payload.get("name")
    if not isinstance(name, str) or not name.strip():
        raise SkillError("name must be a non-empty string")

    raw_risk = payload.get("risk")
    declared_risk = (
        RiskLevel.LOW if raw_risk is None else _risk(raw_risk)
    )

    graph_raw = payload.get("graph")
    if not isinstance(graph_raw, dict):
        raise SkillError("graph must be an object in the ActionGraph shape")
    try:
        graph = graph_from_dict(graph_raw)
    except GraphError as exc:
        raise SkillError(f"graph is not a valid workflow: {exc}") from exc

    action_types = _action_types(graph)
    if not action_types:
        raise SkillError("a skill's workflow must run at least one action")
    unregistered = sorted({name_ for name_ in action_types if not registry.has(name_)})
    if unregistered:
        raise SkillError(
            f"workflow names unregistered capability(ies): {unregistered}; a skill may "
            "only describe actions the registry already provides"
        )

    declared = _str_list(payload.get("capabilities"), "capabilities")
    # The declared capability list is a request expression, so it must at least name
    # real capabilities — but it is never *required* to match the graph, and it is
    # never consulted as a decision. It is a review aid, not an authority.
    invented = sorted({name_ for name_ in declared if not registry.has(name_)})
    if invented:
        raise SkillError(f"declared capability(ies) are not registered: {invented}")

    input_schema = payload.get("input_schema", {})
    if not isinstance(input_schema, dict):
        raise SkillError("input_schema must be an object")

    stamp = float(now if now is not None else time.time())
    return Skill(
        skill_id=str(payload.get("skill_id") or _new_skill_id()),
        name=name.strip(),
        version=int(base_version),
        description=str(payload.get("description") or ""),
        source=str(payload.get("source") or "operator"),
        input_schema=dict(input_schema),
        declared_capabilities=declared,
        resource_scope=str(payload.get("resource_scope") or ""),
        declared_risk=declared_risk,
        graph=graph_to_dict(graph),
        verification_note=str(payload.get("verification") or ""),
        compensable=bool(payload.get("compensable") or False),
        state="stored",
        activated_version=0,
        created_at=stamp,
        updated_at=stamp,
    )


def _action_types(graph: ActionGraph) -> list[str]:
    """Every capability a graph could run, transient action and compensation alike.

    Walks every node (not just the scheduled order) so a compensation action is
    validated exactly as a forward one is — an undo is still an action the registry
    must have and the policy will judge when rollback runs it.
    """
    seen: list[str] = []
    for node in sorted(graph.nodes, key=lambda n: n.node_id):
        for action in (node.action, node.compensation):
            if action is not None and action.type and action.type not in seen:
                seen.append(action.type)
    return seen


# -- store ------------------------------------------------------------------


def _migrate_v0_to_v1(connection: sqlite3.Connection) -> None:
    """One row per skill *version*, keyed by ``(skill_id, version)``.

    Version rows rather than a mutable single row are the point: an activation names a
    version, and bumping must leave the old version's row untouched so nothing can
    resolve an old activation against the new behaviour.
    """
    connection.execute(
        "CREATE TABLE IF NOT EXISTS skills "
        "(skill_id TEXT NOT NULL, version INTEGER NOT NULL, name TEXT NOT NULL, "
        " state TEXT NOT NULL, activated_version INTEGER NOT NULL DEFAULT 0, "
        " updated_at REAL NOT NULL, payload TEXT NOT NULL, "
        " PRIMARY KEY (skill_id, version))"
    )
    connection.execute(
        "CREATE INDEX IF NOT EXISTS skills_name ON skills (name, version)"
    )


MIGRATIONS: tuple[Callable[[sqlite3.Connection], None], ...] = (_migrate_v0_to_v1,)


class SkillStore:
    """Durable skill versions. Its own small store, same discipline as the rest.

    A skill row carries no grant column by construction, and activation is stored as
    ``activated_version`` on the version row it applies to. That is what makes a
    stale (old-version) activation unable to authorize a newer version: the run path
    asks for the *current* version, and only that version's row can say ``active``.
    """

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
                raise SchemaError(
                    f"skill store is schema {version}; this program knows {len(MIGRATIONS)}"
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

    # -- reads -------------------------------------------------------------
    @guarded
    def versions(self, skill_id: str) -> list[Skill]:
        rows = self.connection.execute(
            "SELECT payload FROM skills WHERE skill_id = ? ORDER BY version",
            (skill_id,),
        ).fetchall()
        return [Skill.from_dict(json.loads(row[0])) for row in rows]

    @guarded
    def latest_version(self, skill_id: str) -> int:
        row = self.connection.execute(
            "SELECT MAX(version) FROM skills WHERE skill_id = ?", (skill_id,)
        ).fetchone()
        return int(row[0]) if row and row[0] is not None else 0

    @guarded
    def get(self, skill_id: str, version: int | None = None) -> Skill | None:
        """The skill at ``version``, or its newest version when none is named."""
        if version is None:
            version = self.latest_version(skill_id)
            if version == 0:
                return None
        row = self.connection.execute(
            "SELECT payload FROM skills WHERE skill_id = ? AND version = ?",
            (skill_id, int(version)),
        ).fetchone()
        return Skill.from_dict(json.loads(row[0])) if row else None

    @guarded
    def list(self, *, limit: int = 100) -> list[Skill]:
        """Newest version of each skill, newest-updated first."""
        rows = self.connection.execute(
            "SELECT payload FROM skills AS s WHERE version = "
            "(SELECT MAX(version) FROM skills WHERE skill_id = s.skill_id) "
            "ORDER BY updated_at DESC LIMIT ?",
            (limit,),
        ).fetchall()
        return [Skill.from_dict(json.loads(row[0])) for row in rows]

    # -- writes ------------------------------------------------------------
    @guarded
    def save_new_version(self, skill: Skill) -> None:
        """Insert a validated version. Refuses a duplicate ``(skill_id, version)``."""
        cursor = self.connection.execute(
            "INSERT INTO skills (skill_id, version, name, state, activated_version, "
            " updated_at, payload) VALUES (?, ?, ?, ?, ?, ?, ?) "
            "ON CONFLICT(skill_id, version) DO NOTHING",
            (
                skill.skill_id,
                skill.version,
                skill.name,
                skill.state,
                skill.activated_version,
                skill.updated_at,
                json.dumps(skill.as_dict()),
            ),
        )
        self.connection.commit()
        if cursor.rowcount != 1:
            raise SkillError(
                f"skill {skill.skill_id!r} version {skill.version} already exists"
            )

    @guarded
    def _write_state(
        self, skill_id: str, version: int, *, state: str, activated_version: int, now: float
    ) -> Skill | None:
        row = self.connection.execute(
            "SELECT payload FROM skills WHERE skill_id = ? AND version = ?",
            (skill_id, int(version)),
        ).fetchone()
        if row is None:
            return None
        skill = Skill.from_dict(json.loads(row[0]))
        skill.state = state
        skill.activated_version = int(activated_version)
        skill.updated_at = now
        self.connection.execute(
            "UPDATE skills SET state = ?, activated_version = ?, updated_at = ?, payload = ? "
            "WHERE skill_id = ? AND version = ?",
            (skill.state, skill.activated_version, skill.updated_at,
             json.dumps(skill.as_dict()), skill_id, int(version)),
        )
        self.connection.commit()
        return skill

    @guarded
    def activate(self, skill_id: str, version: int, *, now: float) -> Skill | None:
        """Activate exactly this version. A revoked skill cannot be reactivated."""
        current = self.get(skill_id, version)
        if current is None:
            return None
        if current.state == "revoked":
            raise SkillError("a revoked skill version cannot be reactivated")
        return self._write_state(
            skill_id, version, state="active", activated_version=int(version), now=now
        )

    @guarded
    def disable(self, skill_id: str, *, version: int | None = None, now: float) -> Skill | None:
        target = version if version is not None else self.latest_version(skill_id)
        if target == 0:
            return None
        return self._write_state(
            skill_id, int(target), state="disabled",
            activated_version=0, now=now,
        )

    @guarded
    def revoke(self, skill_id: str, *, now: float) -> int:
        """Revoke every version of a skill, terminally. Returns rows changed.

        Revocation is the safe direction, so it reaches *all* versions rather than
        only the active one: a skill you withdrew must not be runnable by naming a
        version you activated earlier.
        """
        rows = self.connection.execute(
            "SELECT version, payload FROM skills WHERE skill_id = ?", (skill_id,)
        ).fetchall()
        for version, payload in rows:
            skill = Skill.from_dict(json.loads(payload))
            skill.state = "revoked"
            skill.activated_version = 0
            skill.updated_at = now
            self.connection.execute(
                "UPDATE skills SET state = 'revoked', activated_version = 0, updated_at = ?, "
                "payload = ? WHERE skill_id = ? AND version = ?",
                (now, json.dumps(skill.as_dict()), skill_id, int(version)),
            )
        self.connection.commit()
        return len(rows)

    def runnable(self, skill_id: str, *, version: int | None = None) -> Skill:
        """The version that may run now, or raise :class:`SkillError` saying why not.

        The single guard that makes an activation meaningful: the run path asks for
        the *latest* version by default, and a version that is not ``active`` — or
        whose ``activated_version`` names a different version — cannot run. That is
        the stale-activation refusal in one place.
        """
        skill = self.get(skill_id, version)
        if skill is None:
            raise SkillError(f"no such skill {skill_id!r}")
        if skill.state == "revoked":
            raise SkillError("the skill has been revoked and may not run")
        if skill.state != "active":
            raise SkillError(f"the skill is {skill.state}, not active; activate it first")
        if skill.activated_version != skill.version:
            # Defensive: the two can only disagree if a version's behaviour was
            # replaced under an activation that named the old one. Refuse rather than
            # run behaviour nobody activated.
            raise SkillError(
                "this version's activation is stale (it was activated for version "
                f"{skill.activated_version}); reactivate the current version"
            )
        return skill


__all__ = [
    "ALLOWED_CREATE_FIELDS",
    "AUTHORITY_FIELDS",
    "MIGRATIONS",
    "SCHEMA_VERSION",
    "SKILL_STATES",
    "SchemaError",
    "Skill",
    "SkillError",
    "SkillStore",
    "validate_skill_request",
]
