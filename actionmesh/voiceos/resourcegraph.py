"""Populating the resource graph from what the platform already registers.

:mod:`actionmesh.core.resourcegraph` holds the shape of a relationship and the traversal
rules. Nothing was filling it, so "what depends on this service" had no answer. This does
the filling, from records that already exist — a managed service's project, the device it
runs on, the missions that observe it — and nothing else.

Two rules decide what may be written:

* **Every edge states where it came from.** ``configured`` for what a person registered,
  ``observed`` for what the platform saw, ``inferred`` for what it guessed. A decision
  about what to *change* may only rest on the first two; ``Graph.walk`` enforces that
  with ``include_inferred=False``, which is why this module never labels a guess
  ``configured`` to make a walk succeed.
* **Identity is the registry's, not a path or a number.** A service is its registered
  id, a project its project id. A path is not a file identity and a pid is not a process,
  so neither appears here as one.

The graph answers a question recovery needs: *is something this service depends on down
as well?* A mission whose resource has an unhealthy dependency is not repaired, because
restarting it would not help and the attempt would be spent for nothing.
"""

from __future__ import annotations

import hashlib
from typing import Any

from actionmesh.core.resourcegraph import (
    Kind,
    Provenance,
    Ref,
    Relation,
    RelationKind,
)

#: How a managed service's dependencies are named in the graph. A service row carries an
#: optional ``depends_on`` list of service ids; anything else is not a declared
#: dependency, because inferring one from a port or a name would be a guess presented as
#: a fact.
DEPENDS_ON = "depends_on"


def _edge_id(source: Ref, target: Ref, kind: RelationKind) -> str:
    material = f"{source.key()}|{kind.value}|{target.key()}"
    return "edge_" + hashlib.sha256(material.encode("utf-8")).hexdigest()[:16]


def relation(source: Ref, target: Ref, kind: RelationKind, provenance: Provenance,
             *, now: float, evidence: tuple[str, ...] = ()) -> Relation:
    """One edge, with its id derived from the relationship it describes.

    Derived rather than random so re-populating replaces the same edge instead of
    growing the table, and so two readers see the same id for the same fact.
    """
    return Relation(
        edge_id=_edge_id(source, target, kind),
        source=source,
        target=target,
        kind=kind,
        provenance=provenance,
        created_at=now,
        verified_at=now if provenance is Provenance.OBSERVED else None,
        evidence=evidence,
    )


def service_ref(service: dict[str, Any]) -> Ref:
    """A registered service, identified by its registry id rather than its name.

    The name is a label and can change; the id cannot, which is what makes it safe to
    hang relationships from.
    """
    return Ref(
        kind=Kind.SERVICE,
        identity=str(service["service_id"]),
        scope=str(service.get("project_id") or ""),
        label=str(service.get("name") or ""),
        identity_extra={"port": str(service.get("port") or "")},
    )


def project_ref(project: dict[str, Any]) -> Ref:
    return Ref(
        kind=Kind.PROJECT,
        identity=str(project["project_id"]),
        scope=str(project["project_id"]),
        label=str(project.get("name") or ""),
    )


def device_ref(device_id: str, *, scope: str = "") -> Ref | None:
    """A device this platform is registered with. Empty id means no device to name."""
    if not device_id.strip():
        return None
    return Ref(kind=Kind.DEVICE, identity=device_id.strip(), scope=scope)


def edges_for_services(
    services: list[dict[str, Any]],
    projects: list[dict[str, Any]],
    *,
    now: float,
    device_id: str = "",
) -> list[Relation]:
    """Every relationship the registry itself establishes, for a set of services.

    ``belongs_to`` (service → project) and ``runs_on`` (service → device) are
    ``configured``: a person registered this service in this project on this machine.
    ``depends_on`` is only produced when the service row declares it, and is labelled
    ``user_declared`` — a claim its owner made, which is stronger than a guess and weaker
    than an observation.
    """
    projects_by_id = {str(item["project_id"]): item for item in projects}
    by_id = {str(item["service_id"]): item for item in services}
    edges: list[Relation] = []
    for service in services:
        source = service_ref(service)
        project = projects_by_id.get(str(service.get("project_id") or ""))
        if project is not None:
            edges.append(relation(source, project_ref(project), RelationKind.BELONGS_TO,
                                  Provenance.CONFIGURED, now=now))
        device = device_ref(device_id, scope=str(service.get("project_id") or ""))
        if device is not None:
            edges.append(relation(source, device, RelationKind.RUNS_ON,
                                  Provenance.CONFIGURED, now=now))
        for dependency_id in service.get("depends_on") or []:
            dependency = by_id.get(str(dependency_id))
            if dependency is None or str(dependency_id) == str(service["service_id"]):
                # A dependency that is not a registered service is not a relationship this
                # graph can assert; and a service depending on itself is not one.
                continue
            edges.append(relation(
                source, service_ref(dependency), RelationKind.DEPENDS_ON,
                Provenance.USER_DECLARED, now=now,
                evidence=(f"service:{service['service_id']}",),
            ))
    return edges


def population(store: Any, *, now: float, device_id: str = "") -> dict[str, Any]:
    """Populate the graph from the project store's own registrations.

    Returns what it wrote. Idempotent: re-running replaces the same edges, so a caller
    may call this on every observation or once at startup without changing the result.
    """
    projects = store.list_projects() if hasattr(store, "list_projects") else []
    services: list[dict[str, Any]] = []
    lister = getattr(store, "list_services", None)
    for project in projects:
        if callable(lister):
            services.extend(lister(str(project["project_id"])))
    edges = edges_for_services(services, projects, now=now, device_id=device_id)
    saver = getattr(store, "save_resource_edges", None)
    written = 0
    if callable(saver):
        written = saver([edge.as_dict() for edge in edges])
    return {
        "projects": len(projects),
        "services": len(services),
        "edges": written,
    }


def blocking_dependency(
    store: Any,
    *,
    service: dict[str, Any],
    observed_states: dict[str, str],
) -> dict[str, Any] | None:
    """A declared dependency of ``service`` that is observed down, or ``None``.

    ``observed_states`` maps a **service id** to the process state the platform most
    recently observed for it ("running", "stopped", "exited", …). Keying by id rather
    than by name means the caller does not have to translate, and a service whose name
    changed is still the same service.

    The states come from the same status read that judged this service, so the answer is
    about the same moment — a state read from a database row would be whenever someone
    last wrote it.

    Only *declared* dependencies are considered. A dependency inferred from a shared port
    or a similar name is a guess, and refusing to repair on a guess is its own wrong.

    Three things do **not** block, deliberately:

    * a dependency whose state is absent or unknown — "could not check" is not "broken";
    * a dependency that is running;
    * a dependency that has never run at all, because nothing has been started for it.
    """
    depends = service.get("depends_on") or []
    if not depends:
        return None
    lister = getattr(store, "list_services", None)
    if not callable(lister):
        return None
    try:
        siblings = {str(item["service_id"]): item for item in lister(str(service["project_id"]))}
    except Exception:
        return None
    for dependency_id in depends:
        dependency = siblings.get(str(dependency_id))
        if dependency is None:
            continue
        state = str(observed_states.get(str(dependency_id)) or "").lower()
        if state in {"stopped", "exited", "terminated", "failed"}:
            return dependency
    return None


def observed_service_states(status_payload: dict[str, Any]) -> dict[str, str]:
    """Map service names to the process state a ``device.server.status`` read reported.

    Keyed by *name* because that is the only thing the status payload carries per row;
    :func:`states_by_service_id` turns it into the id-keyed form
    :func:`blocking_dependency` expects. Rows without a recognisable state are skipped
    rather than guessed at.

    A restart leaves the previous row behind, so one label can appear twice — a stopped
    historical process and the running one that replaced it. Taking the last row meant
    whichever happened to be written last decided the answer, and a dead row could
    report a live service as down. A running row is the current process and wins; among
    equally-live rows the last one still wins, since they describe the same state.
    """
    states: dict[str, str] = {}
    for row in status_payload.get("servers") or []:
        if not isinstance(row, dict):
            continue
        name = str(row.get("label") or row.get("name") or "")
        state = str(row.get("process_state") or row.get("state") or "")
        if not name or not state:
            continue
        prior = states.get(name)
        if prior == "running" and state != "running":
            # A live row already answered for this label; a stale sibling row must not
            # overwrite it.
            continue
        states[name] = state
    return states


def states_by_service_id(
    states_by_name: dict[str, str], services: list[dict[str, Any]]
) -> dict[str, str]:
    """Re-key observed states from service names to service ids.

    A name two services share within one project is ambiguous, and a status row that
    could be either is not evidence about one of them — so a name matching more than one
    service is dropped rather than assigned to the first match.
    """
    ids_by_name: dict[str, list[str]] = {}
    for service in services:
        ids_by_name.setdefault(str(service.get("name") or ""), []).append(
            str(service.get("service_id") or "")
        )
    out: dict[str, str] = {}
    for name, state in states_by_name.items():
        matches = ids_by_name.get(name) or []
        if len(matches) == 1:
            out[matches[0]] = state
    return out


__all__ = [
    "DEPENDS_ON",
    "blocking_dependency",
    "device_ref",
    "edges_for_services",
    "observed_service_states",
    "population",
    "project_ref",
    "relation",
    "service_ref",
    "states_by_service_id",
]