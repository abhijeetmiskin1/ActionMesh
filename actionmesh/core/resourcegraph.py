"""ResourceGraph X — references to authoritative records, and relationships between them.

ActionMesh already has authoritative registries: devices, projects, managed services,
executions, goals. This module does not replace any of them. A :class:`Ref` is a
*pointer* to a record that lives somewhere else, and a :class:`Relation` is a statement
about two pointers. Copying a project's data in here would create a second place for it
to be wrong.

Two properties shape everything:

* **Provenance is part of the edge.** An edge the operator configured, one an observation
  established, and one inferred from a name are not the same claim. Collapsing them is
  how an inferred dependency starts being treated as a fact, so they are separate values
  and a traversal can refuse to follow the weakest.
* **Scope is enforced during traversal, not after it.** Filtering the output of a walk
  that already visited an unauthorised node would leak its existence through the shape
  of what came back — a missing node versus a filtered one is itself information. So a
  node the caller may not see is never entered, and a query reports how many were
  skipped without naming them.

Identity matters too: a PID is not a process, and a display name is not a resource. A
process reference carries the device plus the verified instance identity, because that
is what distinguishes the process from a later one that reused the pid.
"""

from __future__ import annotations

import time
from dataclasses import dataclass, field
from enum import StrEnum
from typing import Any


class Kind(StrEnum):
    """What a reference points at. Deliberately the same set the platform registers."""

    DEVICE = "device"
    PROJECT = "project"
    WORKSPACE = "workspace"
    FILE = "file"
    DIRECTORY = "directory"
    APPLICATION = "application"
    PROCESS = "process"
    SERVICE = "service"
    ENDPOINT = "endpoint"
    CONFIGURATION = "configuration"
    CAPABILITY = "capability"
    GOAL = "goal"
    MISSION = "mission"
    EXECUTION = "execution"
    OBSERVATION = "observation"
    RECEIPT = "receipt"
    AGENT = "agent"
    PROVIDER = "provider"
    MODEL = "model"


class Provenance(StrEnum):
    """How a relationship came to be believed.

    Ordered by how much weight it can carry. ``INFERRED`` is the default because a
    relationship nobody established is a guess, and treating a guess as an observation
    is the mistake this enum exists to make impossible.
    """

    CONFIGURED = "configured"
    OBSERVED = "observed"
    USER_DECLARED = "user_declared"
    INFERRED = "inferred"
    UNKNOWN = "unknown"

    @property
    def is_evidence(self) -> bool:
        """Whether this edge may be relied on for a consequential decision.

        An inferred edge is useful for suggesting what to look at and must not be
        relied on for what to change; an unknown one is not even that.
        """
        return self in {Provenance.CONFIGURED, Provenance.OBSERVED, Provenance.USER_DECLARED}


class RelationKind(StrEnum):
    BELONGS_TO = "belongs_to"
    RUNS_ON = "runs_on"
    CONTAINS = "contains"
    DEPENDS_ON = "depends_on"
    USES_CONFIGURATION = "uses_configuration"
    OBSERVES = "observes"
    MODIFIES = "modifies"
    VERIFIES = "verifies"
    AUTHORIZES = "authorizes"
    PRODUCED_BY = "produced_by"
    AFFECTS = "affects"
    CONFLICTS_WITH = "conflicts_with"
    RECOVERED_BY = "recovered_by"
    REPLACES = "replaces"
    ASSOCIATED_WITH = "associated_with"


@dataclass(frozen=True)
class Ref:
    """A pointer to one authoritative record.

    ``scope`` is the project or owner the caller must be authorised for. It is a
    property of the reference rather than of the query because the same device can be
    legitimately visible from one project and not another, and a reference that did not
    say which would have to be resolved by guessing.

    ``identity`` carries the stable identity from the owning registry — a device's
    enrolled id, a project's id, a process's verified instance identity. A path alone is
    not a file identity, and a pid alone is not a process.
    """

    kind: Kind
    identity: str
    scope: str = ""
    label: str = ""
    identity_extra: dict[str, str] = field(default_factory=dict)

    def key(self) -> str:
        return f"{self.kind.value}:{self.identity}"

    def as_dict(self) -> dict[str, Any]:
        return {
            "kind": self.kind.value,
            "identity": self.identity,
            "scope": self.scope,
            "label": self.label,
            "identity_extra": dict(self.identity_extra),
        }

    @staticmethod
    def from_dict(raw: dict[str, Any]) -> Ref | None:
        try:
            kind = Kind(str(raw.get("kind") or ""))
        except ValueError:
            return None
        identity = str(raw.get("identity") or "").strip()
        if not identity:
            return None
        extra = raw.get("identity_extra")
        return Ref(
            kind=kind,
            identity=identity,
            scope=str(raw.get("scope") or ""),
            label=str(raw.get("label") or ""),
            identity_extra=(
                {str(k): str(v) for k, v in extra.items()} if isinstance(extra, dict) else {}
            ),
        )


def process_ref(device_id: str, pid: int, instance: str, *, scope: str = "") -> Ref:
    """A process reference that can tell this process from a later one reusing the pid.

    ``instance`` is the verified identity from the native helper. Without it the
    reference would name a number the OS reuses, which is the identity bug the process
    helper exists to prevent — so this constructor requires it.
    """
    if not instance:
        raise ValueError("a process reference needs a verified instance identity, not just a pid")
    return Ref(
        kind=Kind.PROCESS,
        identity=f"{device_id}:{pid}:{instance}",
        scope=scope,
        identity_extra={"device_id": device_id, "pid": str(pid), "instance": instance},
    )


@dataclass(frozen=True)
class Relation:
    """One directed relationship, with where it came from and whether it still holds."""

    edge_id: str
    source: Ref
    target: Ref
    kind: RelationKind
    provenance: Provenance = Provenance.INFERRED
    #: When the relationship was asserted, and when it was last confirmed. A
    #: relationship is not a permanent fact: a service move invalidates a ``RUNS_ON``.
    created_at: float = 0.0
    verified_at: float | None = None
    evidence: tuple[str, ...] = ()
    stale: bool = False

    def as_dict(self) -> dict[str, Any]:
        return {
            "edge_id": self.edge_id,
            "source": self.source.as_dict(),
            "target": self.target.as_dict(),
            "kind": self.kind.value,
            "provenance": self.provenance.value,
            "created_at": self.created_at,
            "verified_at": self.verified_at,
            "evidence": list(self.evidence),
            "stale": self.stale,
        }


class Visibility:
    """What a caller may see, asked per node rather than applied to a finished walk.

    The store calls this *before entering* a node. An implementation that says no keeps
    the node's existence, name and edges out of the result entirely.
    """

    def __call__(self, ref: Ref) -> bool:  # pragma: no cover - structural
        return True


@dataclass(frozen=True)
class Traversal:
    """The bounded result of walking from one node."""

    #: Nodes reached, in breadth-first order, excluding refused ones.
    reached: tuple[Ref, ...] = ()
    edges: tuple[Relation, ...] = ()
    #: How many nodes were not entered because the caller may not see them. The count
    #: is reported; the nodes are not, because a name would be the leak.
    skipped: int = 0
    #: True when the walk stopped at a limit rather than running out of graph.
    truncated: bool = False

    def as_dict(self) -> dict[str, Any]:
        return {
            "reached": [ref.as_dict() for ref in self.reached],
            "edges": [edge.as_dict() for edge in self.edges],
            "skipped": self.skipped,
            "truncated": self.truncated,
        }


#: Stops a traversal from fanning out through a graph with cycles. Small on purpose:
#: a question about "what depends on this" is answered a few hops out, and the walk
#: should say it stopped rather than quietly return the whole component.
MAX_DEPTH = 3
MAX_NODES = 200


class Graph:
    """In-memory relationship store over references to records held elsewhere.

    Persistence is the caller's: this holds the shape of the graph, and a store that
    keeps it in the existing SQLite database can serialise ``edges()``. Keeping it free
    of a database handle is what lets the traversal rules be tested without one.
    """

    def __init__(self) -> None:
        self._edges: dict[str, Relation] = {}

    def add(self, relation: Relation) -> Relation:
        """Record an edge, replacing one with the same id."""
        self._edges[relation.edge_id] = relation
        return relation

    def remove(self, edge_id: str) -> bool:
        return self._edges.pop(edge_id, None) is not None

    def edges(self) -> tuple[Relation, ...]:
        return tuple(self._edges.values())

    def mark_stale(self, predicate: Any) -> int:
        """Mark edges stale when ``predicate`` says they no longer hold.

        A stale edge is kept rather than deleted: it was true once, and a reader asking
        "what used to depend on this" is a reasonable question. What it must not be is
        silently treated as current.
        """
        changed = 0
        for edge_id, edge in list(self._edges.items()):
            if predicate(edge) and not edge.stale:
                self._edges[edge_id] = Relation(
                    edge_id=edge.edge_id, source=edge.source, target=edge.target,
                    kind=edge.kind, provenance=edge.provenance,
                    created_at=edge.created_at, verified_at=edge.verified_at,
                    evidence=edge.evidence, stale=True,
                )
                changed += 1
        return changed

    def walk(
        self,
        start: Ref,
        *,
        visible: Visibility | None = None,
        kinds: tuple[RelationKind, ...] = (),
        include_inferred: bool = True,
        max_depth: int = MAX_DEPTH,
        max_nodes: int = MAX_NODES,
        now: float | None = None,
    ) -> Traversal:
        """Breadth-first from ``start``, refusing nodes the caller may not see.

        ``kinds`` restricts which relationship types are followed. ``include_inferred``
        may be turned off by a caller that needs only established edges — a decision
        about what to *change* should not rest on an inferred dependency, while a
        suggestion about what to *look at* reasonably can.

        A refused node is never entered, so its own edges never appear and its name
        never reaches the result. The count of refusals is reported so a caller can tell
        "nothing there" from "there is something you cannot see".
        """
        moment = now if now is not None else time.monotonic()
        seen: set[str] = {start.key()}
        reached: list[Ref] = []
        used: list[Relation] = []
        skipped = 0
        truncated = False
        frontier: list[tuple[Ref, int]] = [(start, 0)]
        while frontier:
            node, depth = frontier.pop(0)
            if depth >= max_depth:
                if any(edge.source.key() == node.key() for edge in self._edges.values()):
                    truncated = True
                continue
            for edge in self._edges.values():
                if edge.source.key() != node.key() or edge.stale:
                    continue
                if kinds and edge.kind not in kinds:
                    continue
                if edge.provenance is Provenance.INFERRED and not include_inferred:
                    continue
                target = edge.target
                if target.key() in seen:
                    continue
                if visible is not None and not visible(target):
                    # Not entered, not named.
                    skipped += 1
                    seen.add(target.key())
                    continue
                seen.add(target.key())
                if len(reached) >= max_nodes:
                    truncated = True
                    continue
                reached.append(target)
                used.append(edge)
                frontier.append((target, depth + 1))
        return Traversal(tuple(reached), tuple(used), skipped, truncated)

    def as_dict(self) -> list[dict[str, Any]]:
        return [edge.as_dict() for edge in self._edges.values()]


__all__ = [
    "MAX_DEPTH",
    "MAX_NODES",
    "Graph",
    "Kind",
    "Provenance",
    "Ref",
    "Relation",
    "RelationKind",
    "Traversal",
    "Visibility",
    "process_ref",
]
