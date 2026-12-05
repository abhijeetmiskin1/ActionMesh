"""C8 REST API around the trusted ActionMesh core boundaries."""

from __future__ import annotations

import asyncio
import contextlib
import hashlib
import hmac
import json
import logging
import os
import re
import sqlite3
import time
import uuid
from collections.abc import AsyncIterator, Awaitable, Callable, Mapping
from contextlib import asynccontextmanager, suppress
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

from fastapi import FastAPI, HTTPException, Request, WebSocket, WebSocketDisconnect
from fastapi.responses import HTMLResponse, JSONResponse, Response, StreamingResponse

from actionmesh import PROTOCOL_VERSION, __version__
from actionmesh.agent import parallelworld
from actionmesh.agent.browser_bridge import browser_bridge_config_from_env
from actionmesh.agent.commands import CommandPolicy
from actionmesh.agent.config import AgentConfig, AgentConfigError
from actionmesh.agent.definitions import PROVIDER, register_device_actions
from actionmesh.agent.paths import Workspace
from actionmesh.agent.presence import LaptopAgent
from actionmesh.agent.processes import CONTINUUM_NAME, ProcessObservation
from actionmesh.agent.provider import LaptopProvider
from actionmesh.agent.runner import CommandRunner
from actionmesh.agent.verification import register_device_strategies
from actionmesh.core.audit import AuditLog, FileAuditAnchor, SqliteAuditBackend
from actionmesh.core.config import AppConfig
from actionmesh.core.credentials import Credential, CredentialError, CredentialStore
from actionmesh.core.devices import DeviceRegistry, SQLiteDeviceRegistry
from actionmesh.core.executor import CancelledAfterClaim, ExecutionEngine
from actionmesh.core.graph.builder import graph_from_actions
from actionmesh.core.graph.errors import GraphError
from actionmesh.core.graph.serialization import graph_from_dict
from actionmesh.core.identity import IdentityError, IdentityStore, SQLiteIdentityStore
from actionmesh.core.intent_compiler import IntentCompiler
from actionmesh.core.output import (
    MAX_DOCUMENT_BYTES,
    OUTPUT_EVENT_TYPE,
    WHOLE_DOCUMENT_STREAMS,
)
from actionmesh.core.pairing import PairingError, PairingService, format_code
from actionmesh.core.permissions import Consent, ConsentStore, PolicyContext, PolicyEngine
from actionmesh.core.permissions.risk import max_risk
from actionmesh.core.planner import Planner, RuleBasedPlanner
from actionmesh.core.ratelimit import RateLimiter
from actionmesh.core.registry import ActionRegistry, check_params
from actionmesh.core.secret import load_key
from actionmesh.core.storage import SQLiteStore
from actionmesh.core.streaming import StreamTicketStore
from actionmesh.dashboard import (
    icon as icon_svg,
)
from actionmesh.dashboard import (
    manifest,
    page,
)
from actionmesh.dashboard import (
    service_worker as service_worker_source,
)
from actionmesh.protocol.models import (
    Action,
    ActionGraph,
    ApprovalRequest,
    DeviceInfo,
    DeviceKind,
    Identity,
    MeshEvent,
    Policy,
    PolicyDecision,
    PolicyRule,
    RiskLevel,
)
from actionmesh.protocol.validate import validate_action, validate_identity
from actionmesh.providers import default_mock_providers
from actionmesh.providers.base import ProviderError
from actionmesh.voice import page as voice_page
from actionmesh.voiceos import (
    Orchestrator,
    Reasoner,
    TaskSession,
    VoiceOsStore,
    load_templates,
    model_bridge,
    vantage_bridge,
    vantage_compat,
)
from actionmesh.voiceos.arena import Claim, Proposal, Role, Verdict, arbitrate
from actionmesh.voiceos.automation_run import Runner, schedule_next
from actionmesh.voiceos.automation_scheduler import Scheduler, summarize_run
from actionmesh.voiceos.automation_store import AutomationStore
from actionmesh.voiceos.continuum import Continuum, GoalContract, GoalState
from actionmesh.voiceos.coordinator import Coordinator
from actionmesh.voiceos.diagnosis import unobserved
from actionmesh.voiceos.diagnosis_flow import (
    analysis_step,
    analyze,
    describe,
    last_log_step,
    log_excerpt,
)
from actionmesh.voiceos.llm import (
    BridgeError,
    BridgeUnavailable,
    bridge_config_from_env,
    build_analyst,
    build_catalogue,
    build_planner,
    build_provider,
    llm_config_from_env,
)
from actionmesh.voiceos.mcp_manager import McpConfigError, McpManager
from actionmesh.voiceos.mcp_store import McpServerStore, McpStoreError
from actionmesh.voiceos.mission_budget import MissionBudget, MissionLimits
from actionmesh.voiceos.mission_store import MissionStore
from actionmesh.voiceos.models import Conversation
from actionmesh.voiceos.project_goals import ProjectGoalStore
from actionmesh.voiceos.reasoning import describe_session
from actionmesh.voiceos.recovery import RecoveryRunner
from actionmesh.voiceos.recovery_adapters import ContinuumExecutor, PolicyAuthorizer
from actionmesh.voiceos.runtime_observer import RuntimeObserver
from actionmesh.voiceos.skillforge import (
    Skill,
    SkillError,
    SkillStore,
    validate_skill_request,
)
from actionmesh.voiceos.targeting import TargetChoice, default_target
from actionmesh.voiceos.targeting import current as targeting_current
from actionmesh.voiceos.targeting import resolve as resolve_target
from actionmesh.voiceos.trust_switch import TrustSwitch
from actionmesh.voiceos.workflow_draft import draft as workflow_draft
from actionmesh.voiceos.workflow_draft import draft_to_body
from actionmesh.voiceos.workflows import (
    Workflow,
    WorkflowError,
    describe_workflow,
    new_workflow_id,
    validate_workflow,
)

#: Loopback addresses, and nothing else. A deployment behind a relay sets
#: ``ACTIONMESH_ALLOW_REMOTE_PAIRING`` deliberately rather than adding an address
#: here, because "which networks count as being in the room" is not something the
#: protocol should pretend to know.
_LOCAL_HOSTS = frozenset({"127.0.0.1", "::1"})


_background_tasks: set[asyncio.Task[Any]] = set()
"""Retained so a fire-and-forget automation notification is not left to the
garbage collector mid-flight (RUF006): referenced until the done-callback
discards it."""


def _enum(enum_type: type, value: Any, field: str) -> Any:
    try:
        return enum_type(value)
    except (TypeError, ValueError) as exc:
        raise ValueError(f"invalid {field}: {value!r}") from exc


def _current_service_revision(store: Any, service_id: str) -> int | None:
    """The revision the registered service is at now, read at the moment of the check.

    The approval boundary uses this rather than a value captured when the repair parked:
    the whole question is whether the definition moved *since* then.
    """
    if store is None:
        return None
    service = store.get_service(service_id)
    if service is None:
        return None
    return int(service.get("revision") or 1)


def _recovery_resume_refusal(
    action_id: str, store: Any, *, pending: Any = None, services: Any = None
) -> str:
    """Why a parked autonomous repair must not resume, or ``""`` when it may.

    An ordinary parked action has no mission behind it and returns ``""`` — this gate
    only governs repairs. For one that does, the mission has to still be in a state
    that may act, and the operation about to run has to be the operation a person
    approved. Checking here — before ``engine.resume`` produces the effect — is the
    difference between an approval and an unexamined bypass.

    ``pending`` is the engine's parked graph, when the caller can supply it. It lets the
    binding be compared against what is actually about to be dispatched rather than only
    against what was written down: if the parked action's arguments no longer hash to the
    digest the approval was recorded against, it is not the same operation.
    """
    if store is None or not hasattr(store, "action_binding"):
        return ""
    try:
        binding = store.action_binding(action_id)
    except Exception:
        return "the mission behind this action could not be read, so it was not resumed"
    if binding is None:
        # Not a recovery action; the ordinary approval path governs it.
        return ""
    mission_id = str(binding.get("mission_id") or "")
    loaded = store.get_mission(mission_id)
    if loaded is None:
        return f"the mission {mission_id!r} behind this repair no longer exists"
    mission, _due = loaded
    if mission.state.terminal or mission.state.value in {"paused", "blocked", "escalated"}:
        return f"the mission is {mission.state.value}, so it may not initiate this repair"
    if mission.expires_at is not None and time.time() >= mission.expires_at:
        return "the mission has expired, so it may not initiate this repair"
    # Deliberately no budget check here. The attempt behind a parked repair was already
    # reserved when it was proposed — `RecoveryRunner.attempt` spends the budget *before*
    # dispatching, and a parked execution is a dispatch that happened and is waiting for
    # a person. Resuming it takes no new reservation, so re-checking `repairs` against
    # `max_repairs` double-counted the very attempt it was gating. Found live: under
    # `approval_required` the last budgeted repair could never run — with `max_repairs=1`
    # the only attempt available was refused at the approval boundary ("the repair budget
    # is spent") because that one reservation already filled the budget. A budget that
    # cannot spend its last attempt is a budget of N-1 for every approval-gated mission.
    # The guard that must remain is the one below: comparing the operation about to run
    # with the one that was approved, and the service revision it was prepared against.
    # The operation about to run must be the one that was recorded. This is checked
    # last, because a mission that may not act at all is the more useful refusal.
    recorded = str(binding.get("proposal_digest") or "")
    action_type = str(binding.get("action_type") or "")
    parameters = binding.get("parameters") or {}
    if action_type and recorded:
        from actionmesh.voiceos.recovery import proposal_digest

        if proposal_digest(action_type, parameters, mission_id) != recorded:
            return "the recorded repair no longer matches the arguments it was approved for"
    if pending is not None:
        try:
            parked_graph = pending[0]
        except Exception:
            parked_graph = None
        node_action = None
        if parked_graph is not None:
            for node in getattr(parked_graph, "nodes", ()):
                if getattr(node, "action", None) is not None:
                    node_action = node.action
                    break
        if node_action is not None and action_type and recorded:
            from actionmesh.voiceos.recovery import proposal_digest

            if proposal_digest(
                node_action.type, dict(node_action.parameters or {}), mission_id
            ) != recorded:
                return "the parked operation is not the one this approval was given for"
    # Last, because it needs the operation to be the right one first: the *definition*
    # this repair was prepared against must still be the definition the service has.
    # An approval authorises one operation on one revision — not whatever the service
    # is redefined to while the decision is pending. A binding with no recorded
    # revision (written before revisions existed) cannot prove this, so it fails closed.
    bound_service = str(binding.get("service_id") or "")
    bound_revision = int(binding.get("service_revision") or 0)
    if bound_service:
        current = _current_service_revision(services, bound_service)
        if current is None:
            return (
                "the service this repair acts on is no longer registered, so the "
                "approval cannot be honoured"
            )
        if bound_revision and current != bound_revision:
            return (
                f"the service definition changed (revision {bound_revision} → {current}) "
                "after this repair was approved; the old approval cannot authorise the "
                "new definition and the repair was not run"
            )
    return ""


def _policy_status(policy: Any, note: str) -> dict[str, Any]:
    """What the shell may say about the standing policy, without exposing authority.

    Read-only and non-authoritative: it reports whether a policy is configured and the
    *shape* of what it allows, so the UI can explain deny-by-default and list the
    actions the operator has allowed/asked about. It never returns a way to change the
    policy -- that stays the operator's file -- and a request body that tried to carry
    `policy` is still refused by ``_context``.
    """
    rules = []
    for rule in getattr(policy, "rules", ()) or ():
        rules.append({
            "action": str(getattr(rule, "action", "")),
            "decision": str(getattr(getattr(rule, "decision", ""), "value",
                                    getattr(rule, "decision", ""))),
        })
    default = getattr(policy, "default_decision", None)
    default_value = getattr(default, "value", default)
    configured = bool(rules) or str(default_value) == "allow"
    return {
        "configured": configured,
        "default_decision": str(default_value or "deny"),
        "rule_count": len(rules),
        "rules": rules,
        "note": str(note or ""),
    }


def _load_standing_policy(config: Any) -> tuple[Any, str]:
    """The configured policy, or the fail-closed default and why it is the default.

    A policy file that will not parse is not a licence to allow things: it is treated
    as "no policy", which denies everything and reports the parse error. Silently
    falling back to a permissive default would turn a typo into an open door.
    """
    from actionmesh.protocol.models import Policy

    path = str(getattr(config, "policy_file", "") or "").strip()
    if not path:
        return Policy(), ""
    try:
        raw = json.loads(Path(path).read_text(encoding="utf-8"))
    except FileNotFoundError:
        return Policy(), f"policy file {path!r} does not exist; every action is denied"
    except (OSError, ValueError) as exc:
        return Policy(), f"policy file {path!r} could not be read: {type(exc).__name__}"
    if not isinstance(raw, dict):
        return Policy(), f"policy file {path!r} is not a JSON object; every action is denied"
    return _policy(raw), ""


def _policy(raw: Any) -> Policy:
    if raw is None:
        return Policy()
    if not isinstance(raw, dict):
        raise ValueError("policy must be an object")
    rules = []
    for index, item in enumerate(raw.get("rules", [])):
        if not isinstance(item, dict):
            raise ValueError(f"policy.rules[{index}] must be an object")
        rules.append(
            PolicyRule(
                action=str(item.get("action", "")),
                decision=_enum(PolicyDecision, item.get("decision", "deny"), "decision"),
                note=str(item.get("note", "")),
                limits=dict(item.get("limits", {})),
                permissions=list(item.get("permissions", [])),
            )
        )
    return Policy(
        rules=rules,
        default_decision=_enum(
            PolicyDecision, raw.get("default_decision", "deny"), "default_decision"
        ),
    )


def _validated_graph(raw: Any) -> ActionGraph:
    graph = graph_from_dict(raw)
    for node in graph.nodes:
        if node.action is not None:
            node.action = validate_action(node.action)
        if node.compensation is not None:
            node.compensation = validate_action(node.compensation)
    return graph


def _context(
    payload: dict[str, Any],
    consent_store: ConsentStore,
    *,
    credential: Credential | None = None,
    credentials: CredentialStore | None = None,
    policy: Policy | None = None,
) -> PolicyContext:
    from actionmesh.core.permissions.context import build_context

    if "grants" in payload:
        raise ValueError("permission grants are server-side; use /consents")
    if "policy" in payload:
        # A request body may not supply the rules it will be judged by. `_policy` used
        # to accept one, and a route that built its graph and then wrote matching
        # `allow` rules for it was therefore authorizing itself — the capability ran
        # whether or not the actor held the consent it needs, while an ordinary
        # `/execute` of the same capability was denied. Every consequential route now
        # passes the deployment's standing policy explicitly.
        raise ValueError("permission policy is server-side; use ACTIONMESH_POLICY_FILE")
    policy = policy if policy is not None else _policy(None)
    if credential is not None:
        # A paired device's principal comes from its credential, not from the body.
        # Letting the request name its own actor would make "who asked for this"
        # whatever the caller said it was, which is the opposite of C19.
        actor = Identity(
            id=credential.actor_id, kind="device", display=credential.device_id
        )
        claimed = payload.get("actor")
        if claimed is not None:
            named = validate_identity(claimed)
            if named is not None and named.id != actor.id:
                raise ValueError(
                    f"actor {named.id!r} does not match the paired device "
                    f"({actor.id!r}); a credential cannot act as someone else"
                )
        grants = (
            credentials.grants_for(credential) if credentials is not None else []
        )
        return build_context(None, None, actor, grants=grants, policy=policy)
    requested = validate_identity(payload.get("actor"))
    if requested is None:
        return build_context(None, None, None, policy=policy)
    return build_context(
        None, None, requested, grants=consent_store.grants_for(requested.id), policy=policy
    )


def _actor_for(request: Request) -> str:
    """The actor a loopback project request is acting as.

    These routes are local-operator only, so the acting principal is the local
    operator. It is named once here rather than spelled inline in every audit record,
    so the two can never disagree.
    """
    credential = getattr(request.state, "credential", None)
    actor = getattr(credential, "actor_id", "") if credential is not None else ""
    return str(actor or "voiceos-local")


def _require_permission(request: Request, scope: str, *, project_id: str = "") -> None:
    """Refuse a local project route when the operator holds no live grant for ``scope``.

    The project routes are loopback-only, but "reached over loopback" is not the same
    authority as "allowed to redefine what a managed service runs". A grant is the
    human's act; this checks for one rather than assuming the bound-origin channel
    already implied it.
    """
    store = getattr(request.app.state, "consent_store", None)
    if store is None:
        raise HTTPException(status_code=503, detail="the consent store is unavailable")
    actor = _actor_for(request)
    # A grant names exactly one scope (`PermissionGrant.scope`), so this is an equality
    # test — an earlier version looked for a `scopes` collection that does not exist and
    # would have refused every change regardless of what the operator had granted.
    for grant in store.grants_for(actor):
        if grant.is_expired(datetime.now(UTC)):
            continue
        if str(getattr(grant, "scope", "")) == scope:
            del project_id
            return
    raise HTTPException(
        status_code=403,
        detail=f"{scope!r} has not been granted to {actor!r}, so the change was refused",
    )


#: The service fields a caller may supply, and the checks each must pass. One table,
#: used by registration and by a definition change, so the two paths cannot drift apart
#: and a field cannot be validated on one and accepted blindly on the other.
def _held_resources(store: Any) -> list[dict[str, Any]]:
    """Live resource claims, or an empty list when the store cannot say.

    Never raises: the runtime view is a diagnostic, and a store that cannot answer is
    reported as "nothing held" rather than taking the whole readiness route down.
    """
    if store is None:
        return []
    listing = getattr(store, "resource_claims", None)
    if not callable(listing):
        return []
    try:
        return list(listing(now=time.time()))
    except Exception:
        return []


def _validated_service_fields(
    payload: dict[str, Any],
    *,
    store: Any,
    provider: Any,
    workspace: Any,
    project_id: str,
    require: tuple[str, ...],
    partial: bool,
    current: dict[str, Any] | None = None,
    forbid: set[str] | None = None,
) -> dict[str, Any]:
    """Validate a service definition body and return the store-ready fields.

    One function for registration and for a definition change, so the two paths cannot
    drift apart and a field cannot be validated on one and accepted blindly on the
    other. A partial change is judged against the *effective* definition — the current
    row with the changes applied — because arguments are only safe or unsafe relative
    to the command they run under.
    """
    allowed = {
        "name", "command", "arguments", "working_directory", "port", "health_path",
        "expected_status", "timeout_ms", "depends_on",
    }
    if set(payload) - allowed or (forbid and set(payload) & forbid):
        raise HTTPException(status_code=422, detail="invalid managed service fields")
    if not partial and not set(require).issubset(payload):
        raise HTTPException(status_code=422, detail="invalid managed service fields")
    fields: dict[str, Any] = {}
    base = current or {}

    if "name" in payload:
        name = payload["name"]
        if (not isinstance(name, str) or not name.strip() or len(name) > 80
                or any(ch not in "abcdefghijklmnopqrstuvwxyzABCDEFGHIJKLMNOPQRSTUVWXYZ0123456789-_"
                       for ch in name)):
            raise HTTPException(
                status_code=422, detail="name must use letters, numbers, dash, or underscore")
        fields["name"] = name
    if "command" in payload:
        command = payload["command"]
        if not isinstance(command, str) or not command.strip():
            raise HTTPException(status_code=422, detail="command must be a configured program")
        fields["command"] = command
    if "arguments" in payload or "command" in payload:
        args = payload.get("arguments", base.get("arguments", []))
        if (not isinstance(args, list) or len(args) > 64
                or any(not isinstance(arg, str) or len(arg) > 4096 for arg in args)):
            raise HTTPException(
                status_code=422,
                detail="provide a configured command and bounded string arguments")
        fields["arguments"] = list(args)
    if "port" in payload:
        port = payload["port"]
        if type(port) is not int or not 1024 <= port <= 65535:
            raise HTTPException(status_code=422, detail="port must be 1024..65535")
        fields["port"] = port
    if "working_directory" in payload:
        workdir = payload["working_directory"]
        if not isinstance(workdir, str) or workdir.startswith("/") or ".." in Path(workdir).parts:
            raise HTTPException(
                status_code=422, detail="working_directory must stay inside the project")
        fields["working_directory"] = workdir
    if "health_path" in payload:
        health_path = payload["health_path"]
        if (not isinstance(health_path, str) or not health_path.startswith("/")
                or health_path.startswith("//")
                or any(ch in health_path for ch in "\r\n\x00") or len(health_path) > 1024):
            raise HTTPException(
                status_code=422, detail="health_path must be a local absolute path")
        fields["health_path"] = health_path
    if "expected_status" in payload:
        expected_status = payload["expected_status"]
        if type(expected_status) is not int or not 100 <= expected_status <= 599:
            raise HTTPException(status_code=422, detail="expected_status must be 100..599")
        fields["expected_status"] = expected_status
    if "timeout_ms" in payload:
        timeout_ms = payload["timeout_ms"]
        if type(timeout_ms) is not int or not 100 <= timeout_ms <= 10000:
            raise HTTPException(status_code=422, detail="timeout_ms must be 100..10000")
        fields["timeout_ms"] = timeout_ms
    if "depends_on" in payload:
        depends_on = payload["depends_on"]
        if not isinstance(depends_on, list) or any(
                not isinstance(item, str) for item in depends_on):
            raise HTTPException(
                status_code=422, detail="depends_on must be a list of service ids")
        # Only services registered in this project are dependencies this registry can
        # name. A dependency on anything else would be a relationship the graph could
        # never resolve, and refusing it here keeps the graph honest.
        if depends_on:
            known = {row["service_id"] for row in store.list_services(project_id)}
            if any(item not in known for item in depends_on):
                raise HTTPException(
                    status_code=422,
                    detail="depends_on names services not registered in this project",
                )
        fields["depends_on"] = list(depends_on)

    project = store.get_project(project_id)
    if project is None or project["archived_at"] is not None:
        raise HTTPException(status_code=404, detail="project not found")
    if provider is None or provider.command_policy is None:
        raise HTTPException(
            status_code=409, detail="the configured laptop command policy is unavailable")

    effective = {**base, **fields}
    command = effective.get("command")
    args = effective.get("arguments", [])
    workdir = effective.get("working_directory", "")
    # A stored definition keeps the path already joined to the project root, while a
    # request supplies it project-relative. Joining a stored value again would resolve
    # "<root>/<root>" — which exists nowhere, and made every definition change fail.
    # A partial request's value is the only one that still needs the root.
    if "working_directory" in fields:
        working_relative = "/".join(part for part in (project["root"], workdir) if part)
    else:
        working_relative = workdir or project["root"]
    try:
        resolved_workdir = workspace.resolve(working_relative or ".", must_exist=True)
        if not os.path.isdir(resolved_workdir.absolute):
            raise ValueError("not a directory")
    except Exception as exc:
        raise HTTPException(
            status_code=422, detail="working directory is unavailable inside this project") from exc
    if command:
        decision = provider.command_policy.evaluate(
            command, list(args), working_directory=resolved_workdir.absolute,
        )
        if decision.refused:
            raise HTTPException(
                status_code=422,
                detail="command is not allowed by this laptop's configured command policy",
            )
    # Registration stores the path relative to the project root; the checks above ran
    # on the project-relative form, so translate once, here, for both callers.
    if "working_directory" in fields:
        fields["working_directory"] = working_relative
    return fields


def _resolve_mission_resource(state: Any) -> Any:
    """Turn a mission's resource reference into capability arguments.

    A mission names a resource the way a person would — a registered service id, a
    workspace-relative path. The capability needs the row behind it: a service's name,
    health path and expected status, which only the project store holds.

    Returns ``None`` when the resource does not resolve, which the observer reports as
    ``UNKNOWN``: a mission pointing at something that is gone says nothing about whether
    that thing is healthy.
    """

    def resolve(mission: Any, contract: str, resource: str,
                action_type: str = "") -> tuple[dict[str, Any] | None, Any]:
        if contract in {"http_service", "managed_process"}:
            store = getattr(state, "project_goal_store", None)
            if store is None:
                return None, None
            service = store.get_service(resource)
            if service is None:
                # A mission may name a service the way a person does — "demo-api"
                # rather than its opaque id. Resolve by name *within the mission's
                # project* so two projects can share a name, and refuse when the name
                # is ambiguous rather than picking one.
                matches = [
                    row for row in store.list_services(mission.project_id)
                    if str(row.get("name") or "") == resource
                ] if mission.project_id else []
                service = matches[0] if len(matches) == 1 else None
            if service is None:
                return None, None
            if action_type.endswith(("start", "restart")):
                # A start needs the command it was registered with, not the health
                # parameters a status check takes. Proposing a start with the status
                # arguments produced a repair that was dispatched and could not
                # possibly run.
                #
                # This is shared by both contracts on purpose. It used to live inside
                # the `http_service` branch only, so a `managed_process` mission — which
                # observes the same managed server — resolved a start to `{"name": ...}`
                # alone. That fails the schema, no proposal is built, and the mission
                # escalates "no registered capability can repair this" even though one
                # is registered. Measured as UNKNOWN ownership before, also wrong.
                return (
                    {
                        "name": service["name"],
                        "command": service["command"],
                        "arguments": list(service.get("arguments") or []),
                        "working_directory": service["working_directory"],
                        "port": service["port"],
                    },
                    service.get("expected_status"),
                )
            if contract == "http_service":
                return (
                    {
                        "name": service["name"],
                        "health_path": service["health_path"],
                        "expected_status": service["expected_status"],
                        "service_id": service["service_id"],
                    },
                    service.get("expected_status"),
                )
            return {"name": service["name"]}, None
        if contract in {"file_exists", "file_sha256"}:
            return {"path": resource}, mission.success_conditions[0].get("expected")
        if contract == "app_running":
            return {"app": resource}, None
        return None, None

    return resolve


async def _mission_scheduler(app: FastAPI, stop: asyncio.Event) -> None:
    """Run the mission coordinator until ``stop``.

    One cycle per interval, in a worker thread because observation executes a
    capability and that call blocks. The loop owns nothing: each cycle reads the store,
    takes leases and writes back, so a restart resumes from disk rather than from
    whatever this process was holding.

    A cycle that raises is recorded and the loop continues. A coordinator that died on
    one bad mission would leave every other mission unobserved with no sign why.
    """
    coordinator = getattr(app.state, "mission_coordinator", None)
    if coordinator is None:
        return
    interval = float(getattr(app.state, "mission_interval_s", 15.0))
    while not stop.is_set():
        try:
            await _settle_resumed_missions(app)
            result = await asyncio.to_thread(coordinator.cycle)
            app.state.mission_last_cycle = result.as_dict()
            app.state.mission_last_cycle_at = time.time()
            app.state.mission_coordinator_error = ""
        except Exception as exc:
            app.state.mission_coordinator_error = f"{type(exc).__name__}: {exc}"
        try:
            await asyncio.wait_for(stop.wait(), timeout=interval)
        except TimeoutError:
            continue


async def _settle_resumed_missions(app: FastAPI) -> None:
    """Re-observe the resource behind every repair an approval just resumed.

    The approval route dispatches the effect and records the mission as pending
    verification. This is where that pending verification happens — independently, from
    the mission's own observer — because the execution reporting success is not a verdict
    about the service. Nothing is re-dispatched: an attempt that cannot be observed is
    left as it is rather than repaired again.
    """
    pending = list(getattr(app.state, "mission_resumes_pending", []) or [])
    if not pending:
        return
    store = getattr(app.state, "mission_store", None)
    observer = getattr(app.state, "mission_observer", None)
    if store is None or observer is None:
        app.state.mission_resumes_pending = []
        return
    from actionmesh.voiceos.reconciliation import reconcile_attempts

    summary = await reconcile_attempts(
        store, observer=observer.observe, clock=time.time,
        # This runs immediately after an approved dispatch, so a managed service may
        # still be binding. The configured start-up grace is what tells that apart from
        # a repair that did not work.
        readiness_grace_s=float(getattr(app.state, "mission_readiness_s", 0.0) or 0.0),
        # This is a live settlement, not a restart: without this the recorded reason
        # told a reader a backend process had stopped, which never happened.
        origin="approval",
        # The chain the settled attempt's receipt is written into. Without it a receipt
        # is only ever rebuilt on request, which is reproducible but not evidence.
        audit=app.state.audit,
    )
    app.state.mission_resumes_pending = []
    app.state.mission_resume_summary = summary


def _mission_move(store: Any, mission: Any, action: str, request: Request) -> dict[str, Any]:
    """Pause or resume one mission, refusing a move the lifecycle does not allow.

    A paused mission may resume; a cancelled one may not, because reviving it would undo
    a person's stop. The refusal comes from the mission's own transition table rather
    than a check here, so there is one place that decides what a mission may become.
    """
    from actionmesh.voiceos.continuum_mission import Lifecycle, TransitionError, transition

    target = Lifecycle.PAUSED if action == "pause" else Lifecycle.ACTIVE
    try:
        transition(mission, target, reason=f"a person asked to {action} the mission",
                   now=time.time())
    except TransitionError as exc:
        raise HTTPException(status_code=409, detail=str(exc)) from exc
    due = None if target is Lifecycle.PAUSED else (
        time.time() + float(getattr(request.app.state, "mission_interval_s", 15.0))
    )
    store.save_mission(mission, next_observation_at=due)
    return {"mission": mission.as_dict(), "state": mission.state.value}


def _resume_authorization_refusal(
    app: Any, action_id: str, mission_id: str, parameters: dict[str, Any]
) -> str:
    """Whether the mission's actor may *still* perform this repair, or why not.

    `engine.resume` re-authorizes from the context captured when the action parked, so a
    consent revoked in between is invisible to it — and the effect happens anyway. This
    reads the actor's grants now and asks the same policy engine the dispatch will use.
    A grant that cannot be confirmed is a refusal, not a pass.
    """
    authorizer = getattr(app.state, "mission_authorizer", None)
    registry = getattr(app.state.engine, "registry", None)
    if authorizer is None or registry is None:
        # No recovery authorizer means this build cannot vouch for the repair; that is a
        # reason to refuse only if the action is bound to a mission, which the caller
        # already established.
        return "the repair cannot be re-authorised by this deployment"
    action_type = ""
    binding = None
    store = getattr(app.state, "mission_store", None)
    if store is not None and hasattr(store, "action_binding"):
        with contextlib.suppress(Exception):
            binding = store.action_binding(action_id)
    if binding is not None:
        action_type = str(binding.get("action_type") or "")
        recorded = binding.get("parameters")
        if isinstance(recorded, dict) and recorded:
            parameters = recorded
    if not action_type:
        return "the recorded repair names no action to authorise"
    try:
        definition = registry.get(action_type)
    except Exception:
        return f"{action_type!r} is no longer registered"
    from actionmesh.core.permissions.context import build_context
    from actionmesh.protocol.models import ActionTarget, Identity

    actor = Identity(id=authorizer.actor_id, kind="user", display="")
    action = Action(
        type=action_type,
        parameters=dict(parameters),
        target=ActionTarget(type="device", id=str(binding.get("device_id") or "")) if binding and binding.get("device_id") else None,
        risk_level=definition.risk_level,
    )
    context = build_context(
        action, definition, actor, grants=authorizer.grants_now(),
        policy=app.state.standing_policy,
    )
    outcome = app.state.engine.engine.evaluate(context)
    if outcome.authorizes_execution() or outcome.requires_approval:
        return ""
    reasons = "; ".join(str(item) for item in outcome.reasons or ())
    return reasons or "the mission's actor may no longer perform this repair"


def _mission_request_refusal(payload: dict[str, Any]) -> str:
    """Why a mission request may not carry this body, or ``""`` when it may.

    Authority is never part of a mission: every repair runs as the mission's actor with
    the consents that actor actually holds. A body that tries to carry it is refused
    rather than silently stripped, because a stripped request looks accepted.
    """
    for forbidden in ("grants", "permissions", "allow_high_risk"):
        if forbidden in payload:
            return f"a mission cannot carry {forbidden}; authority comes from consents"
    return ""


def _mission_fields(
    payload: dict[str, Any], *, device_id: Callable[[], str],
    project_exists: Callable[[str], bool] | None = None,
) -> dict[str, Any]:
    """Validate a mission body and return the fields a ``Mission`` is built from.

    One function for both the direct path and a compiled template, so a template cannot
    reach a field the direct request could not. It returns data, not a mission: state and
    scheduling are the caller's decision, and keeping them out of here means the two
    paths cannot disagree about what a valid request is.
    """
    from actionmesh.voiceos.continuum_mission import RecoveryPolicy

    objective = str(payload.get("objective") or "").strip()
    resources = payload.get("resources") or []
    conditions = payload.get("success_conditions") or []
    if not objective:
        raise HTTPException(status_code=422, detail="objective is required")
    if not isinstance(resources, list) or not resources or not all(
        isinstance(item, str) and item.strip() for item in resources
    ):
        raise HTTPException(status_code=422, detail="resources must name at least one")
    if not isinstance(conditions, list) or not conditions or not all(
        isinstance(item, dict) and item.get("kind") for item in conditions
    ):
        raise HTTPException(status_code=422, detail="success_conditions must each name a kind")
    try:
        recovery = RecoveryPolicy(str(payload.get("recovery") or "observe_only"))
    except ValueError as exc:
        raise HTTPException(status_code=422, detail=f"unknown recovery policy: {exc}") from exc
    raw_bound = payload.get("max_repairs", 0)
    if isinstance(raw_bound, bool) or not isinstance(raw_bound, int) or raw_bound < 0:
        raise HTTPException(status_code=422, detail="max_repairs must be 0 or more")
    if recovery.may_repair and raw_bound < 1:
        raise HTTPException(
            status_code=422,
            detail="a repairing mission needs at least one repair attempt",
        )
    # An optional per-mission recovery cooldown (seconds). A durable, configurable
    # contract field: it can only delay a repeat repair, never authorize one, and is
    # distinct from the repair budget (time vs count). Capped so a typo cannot park a
    # mission for days.
    raw_cooldown = payload.get("cooldown_s", 0)
    if isinstance(raw_cooldown, bool) or not isinstance(raw_cooldown, (int, float)) or raw_cooldown < 0:
        raise HTTPException(status_code=422, detail="cooldown_s must be 0 or more seconds")
    if raw_cooldown > 86_400:
        raise HTTPException(status_code=422, detail="cooldown_s must not exceed 86400 seconds")
    expires_at = payload.get("expires_at")
    if expires_at is not None and not isinstance(expires_at, (int, float)):
        raise HTTPException(status_code=422, detail="expires_at must be a timestamp")
    # A repairing mission names the device it acts on; without one a proposal has no
    # target to bind, and the approval boundary would have nothing to revalidate.
    resolved_device = payload.get("device_id")
    if not isinstance(resolved_device, str) or not resolved_device.strip():
        resolved_device = device_id() if recovery.may_repair else ""
    if recovery.may_repair and not resolved_device:
        raise HTTPException(
            status_code=409,
            detail="enable the local laptop agent before creating a repairing mission",
        )
    # A mission that names a project must name one that exists. An unknown project is
    # not a harmless label: a service mission resolves its service by name *within* its
    # project, so a stale or forged id would make the mission point at nothing and fail
    # its observation forever. Bytes there are not authorization, so this checks the
    # store, not the request. An empty id is "unscoped" and needs no project.
    claimed_project = str(payload.get("project_id") or "")
    if claimed_project and project_exists is not None and not project_exists(claimed_project):
        raise HTTPException(status_code=422, detail=f"unknown project {claimed_project!r}")
    return {
        "objective": objective,
        "actor_id": str(payload.get("actor_id") or "voiceos-local"),
        "project_id": claimed_project,
        "device_id": resolved_device or "",
        "resources": tuple(str(item) for item in resources),
        "success_conditions": tuple(dict(item) for item in conditions),
        "recovery": recovery,
        "max_repairs": int(raw_bound),
        "cooldown_s": float(raw_cooldown),
        "expires_at": float(expires_at) if expires_at is not None else None,
    }


def _service_status_now(continuum: Any, device_id: str) -> dict[str, Any]:
    """The process state of every managed server, read now through the real capability.

    Called from a coordinator worker thread *and*, on the recovery path that resumes
    through the approval route, from the event loop. ``asyncio.run`` is only legal in
    the first, so the coroutine is driven on its own loop in a thread when one is
    already running. That path used to raise, and the dependency gate swallowed it —
    so the check that refuses to repair a service whose dependency is down never fired.
    """
    import asyncio
    import concurrent.futures

    from actionmesh.voiceos.continuum import GoalContract, GoalState

    probe = GoalState(
        contract=GoalContract(description="Read managed service state"),
        device_id=device_id,
    )

    def _run() -> Any:
        return asyncio.run(continuum.run_action(probe, "device.server.status", {}))

    try:
        asyncio.get_running_loop()
    except RuntimeError:
        step = _run()
    else:
        # Already on a loop: run the coroutine where it can own one.
        with concurrent.futures.ThreadPoolExecutor(max_workers=1) as pool:
            step = pool.submit(_run).result()
    if step.verified is not True:
        raise RuntimeError("the service status read was not independently verified")
    observed = step.observed or {}
    if not isinstance(observed, dict):
        raise RuntimeError("the service status read produced no observation")
    return observed


def _policy_protected_names(config: Any, workspace_root: str) -> tuple[str, ...]:
    """Names inside the workspace that a file capability must never touch.

    Only the configured policy file's own basename, and only when that file actually
    lives under the workspace root. Denying it by name is enough because the workspace
    matches on any path component: a file at ``<root>/deploy/policy.json`` is denied
    whether it is reached as ``deploy/policy.json`` or ``policy.json``. A machine whose
    policy file lives outside the workspace adds nothing, so its workspace is unchanged.
    """
    path = str(getattr(config, "policy_file", "") or "").strip()
    if not path or not workspace_root:
        return ()
    try:
        policy_path = Path(path).resolve()
        root = Path(workspace_root).resolve()
        policy_path.relative_to(root)
    except (OSError, ValueError):
        return ()
    return (policy_path.name,)


async def _reconcile_missions(app: FastAPI) -> None:
    """Say what can honestly be said about missions a previous process left behind.

    Three outcomes, each recorded on the runtime state so the health route reports them
    instead of a caller having to guess: parked repairs that survived are confirmed,
    ones that did not are marked interrupted, and attempts whose effect is unknown are
    re-observed — never re-dispatched. Best-effort: a mission store that will not answer
    must not stop the service from starting the rest of the product.
    """
    store = getattr(app.state, "mission_store", None)
    app.state.mission_reconciliation = {
        "parked": {"restored": 0, "interrupted": 0},
        "attempts": {"examined": 0, "recovered": 0, "failed": 0, "unknown": 0},
        "processes": {"examined": 0, "running": 0, "gone": 0, "unknown": 0, "adopted": 0},
    }
    if store is None:
        return
    from actionmesh.voiceos.reconciliation import (
        reconcile_attempts,
        reconcile_managed_processes,
        restore_parked_approvals,
    )

    try:
        app.state.mission_reconciliation["parked"] = restore_parked_approvals(
            store, app.state.engine
        )
    except Exception as exc:
        app.state.mission_reconciliation["parked_error"] = (
            f"{type(exc).__name__}: {exc}"
        )
    # A child the previous process started can outlive it. Re-read the kernel for every
    # server the ledger still calls running; only a matching start-instant identity is
    # adopted, so a reused pid never inherits the authority to stop it.
    #
    # This runs BEFORE the attempts are reconciled, and the order is the whole point:
    # reconciling an attempt observes the resource through the capability, and that
    # observation reads this process's registry. Adoption has not happened yet if it
    # runs second, so the observation reports a service that is alive as gone — and the
    # next coordinator cycle then repairs a service that is already running. That was
    # the duplicate repair the restart acceptance caught.
    laptop_provider = next(
        (item for item in getattr(app.state.engine, "providers", ())
         if isinstance(item, LaptopProvider)),
        None,
    )
    if laptop_provider is not None:
        try:
            app.state.mission_reconciliation["processes"] = reconcile_managed_processes(
                laptop_provider
            )
        except Exception as exc:
            app.state.mission_reconciliation["processes_error"] = (
                f"{type(exc).__name__}: {exc}"
            )
    observer = getattr(app.state, "mission_observer", None)
    if observer is not None:
        try:
            app.state.mission_reconciliation["attempts"] = await reconcile_attempts(
                store, observer=observer.observe, clock=time.time,
                audit=app.state.audit,
                # The start-up grace belongs here too. Without it the reconciler had no
                # window to wait in and no deadline to record, so a resource that was
                # still coming up after the restart was repaired a second time — two
                # attempts and two process launches for one failure.
                readiness_grace_s=float(
                    getattr(app.state, "mission_readiness_s", 0.0) or 0.0
                ),
            )
        except Exception as exc:
            app.state.mission_reconciliation["attempts_error"] = (
                f"{type(exc).__name__}: {exc}"
            )


async def _close_missions(state: Any) -> None:
    """Release leases this process holds and close the store.

    Releasing on shutdown is deliberate: the next process can take the missions over
    immediately instead of waiting for a lease to expire. It is safe because the
    coordinator only released what it had finished with — an in-flight dispatch keeps
    its lease until its own attempt settles.
    """
    store = getattr(state, "mission_store", None)
    if store is None:
        return
    # Closing a store that is already gone is not a shutdown failure.
    with contextlib.suppress(Exception):
        store.close()


def _is_local(request: Request) -> bool:
    """True for a request that arrived over loopback.

    Pairing-code *issuance* is gated on this. A code is the artifact a human reads
    off the laptop's screen, so the screen and the request have to be the same
    machine; anyone who can mint a code from the other side of the room has removed
    the human from a ceremony whose entire job is to include one.

    This is a transport-level check and it is deliberately the only one in the
    service: the protocol must not care how a request arrived, but admission has to
    care who could have sent it.
    """
    client = request.client
    return client is not None and client.host in _LOCAL_HOSTS


def _remote_pairing_allowed() -> bool:
    return os.getenv("ACTIONMESH_ALLOW_REMOTE_PAIRING", "").strip().lower() in {
        "1",
        "true",
        "yes",
    }


@asynccontextmanager
async def _lifespan(app: FastAPI) -> AsyncIterator[None]:
    """Keep the local agent's presence fresh while the service is up.

    Registration happens when the app is built, so the device list is never empty
    during startup; only the *loop* belongs to the lifespan. It is stopped explicitly
    rather than abandoned, because an agent that dies with the process never says
    ``device.disconnected`` and leaves a dashboard showing a laptop that has gone.
    """
    agent: LaptopAgent | None = getattr(app.state, "agent", None)
    # Before anything is served: decide what can honestly be said about runs the
    # previous process left behind. Doing this at startup rather than lazily means a
    # client asking "does this execution exist?" gets the same answer as the operator
    # reading the audit -- not an answer that depends on who asked first.
    reconcile = getattr(app.state.engine, "reconcile_interrupted", None)
    if reconcile is not None:
        app.state.startup_reconciliation = await reconcile()
    # The engine above restored the executions it could. Missions need their own pass,
    # and it must run before the coordinator starts: a parked repair whose execution did
    # not survive can no longer be honoured, and an attempt that was in flight has an
    # unknown effect that must be re-observed rather than replayed. Doing this after the
    # scheduler starts would let the first cycle repair on top of it.
    await _reconcile_missions(app)
    stop = asyncio.Event()
    task = asyncio.create_task(agent.run(stop)) if agent is not None else None
    # Startup reconciliation is a snapshot. A process killed hard leaves a lease that
    # has not expired yet, so the replacement declines to touch its runs *now* -- and
    # without a sweep nothing ever looks again, stranding them at ``executing`` for good.
    sweeper = getattr(app.state.engine, "run_lease_sweeper", None)
    sweep_task = asyncio.create_task(sweeper(stop)) if sweeper is not None else None
    # C39: the automation ticker, and the startup reconciliation that must precede it.
    # Both are no-ops until an automation exists, so the cost of wiring them
    # unconditionally is one dictionary lookup per event and one wake-up every 30s.
    scheduler_getter = getattr(app.state, "automation_scheduler", None)
    scheduler = scheduler_getter() if callable(scheduler_getter) else None
    if scheduler is not None:
        # Before the ticker runs: an occurrence a previous process claimed and never
        # started is recorded `missed`, and a stale `next_run_at` is re-armed. Doing
        # this *after* starting the loop would let the first tick claim what the
        # reconciliation was about to account for.
        app.state.startup_automation_missed = scheduler.reconcile()
        scheduler.start()
    continuum = app.state.continuum
    continuum_task = asyncio.create_task(continuum.monitor(stop))
    goal_monitor = getattr(app.state, "project_goal_monitor", None)
    goal_monitor_task = asyncio.create_task(goal_monitor(stop)) if callable(goal_monitor) else None
    # The persistent-mission coordinator. Started here and nowhere else, so the same
    # process that serves requests is the one that observes resources — there is no
    # second entry point and no test harness required to run an autonomous mission.
    coordinator_task = None
    coordinator = getattr(app.state, "mission_coordinator", None)
    if coordinator is not None:
        coordinator_task = asyncio.create_task(_mission_scheduler(app, stop))
    # Reopen every MCP server the operator left enabled. A server that will not start is
    # a degraded capability the health route reports, never a failed boot.
    mcp_manager = getattr(app.state, "mcp_manager", None)
    if mcp_manager is not None:
        await mcp_manager.connect_enabled()
    try:
        yield
    finally:
        stop.set()
        if mcp_manager is not None:
            # Stop the server children before the stores they were described by close.
            await mcp_manager.close()
        # The coordinator first: it is the thing that dispatches, so nothing new may
        # start before the stores it writes to are closed.
        if coordinator_task is not None:
            await asyncio.gather(coordinator_task, return_exceptions=True)
        await _close_missions(app.state)
        await asyncio.gather(continuum_task, return_exceptions=True)
        if goal_monitor_task is not None:
            await asyncio.gather(goal_monitor_task, return_exceptions=True)
        continuum.db.close()
        goal_store = getattr(app.state, "project_goal_store", None)
        if goal_store is not None:
            goal_store.close()
        # Stop the ticker before anything it could be writing to is closed. Its own
        # lock guarantees it is not mid-`execute` when this returns.
        if scheduler is not None:
            await scheduler.stop()
        if sweep_task is not None:
            await asyncio.gather(sweep_task, return_exceptions=True)
        if task is not None:
            await task
        provider = next(
            (
                candidate
                for candidate in app.state.engine.providers
                if candidate.name == PROVIDER
            ),
            None,
        )
        processes = getattr(provider, "processes", None)
        if processes is not None:
            processes.drain()
        # Give up the lease on anything still running here, so the next process can
        # reconcile it immediately instead of waiting for a lease to expire.
        release = getattr(app.state.engine, "release_leases", None)
        if release is not None:
            release()
        voiceos_store = getattr(app.state, "voiceos_store_instance", None)
        if voiceos_store is not None:
            voiceos_store.close()
        automation_store = getattr(app.state, "automation_store_instance", None)
        if automation_store is not None:
            automation_store.close()
        skill_store = getattr(app.state, "skill_store", None)
        if skill_store is not None:
            skill_store.close()
        mcp_store = getattr(app.state, "mcp_store", None)
        if mcp_store is not None:
            mcp_store.close()
        execution_store = getattr(app.state, "execution_store", None)
        if execution_store is not None:
            execution_store.close()
        # C36: durable device plane, closed only if this app opened it. An injected
        # store is the caller's, and closing it here would be this process reaching
        # into something it does not own.
        if getattr(app.state, "devices_owned", False):
            close_devices = getattr(app.state.devices, "close", None)
            if close_devices is not None:
                close_devices()
        if getattr(app.state, "identities_owned", False):
            close_identities = getattr(app.state.identities, "close", None)
            if close_identities is not None:
                close_identities()
        # C37: the consent ledger is a SQLite connection when a durable location is
        # configured. Releasing it here is what lets a replacement process open the
        # same file immediately, instead of waiting for the dying process to be reaped.
        if getattr(app.state, "consents_owned", False):
            close_consents = getattr(app.state.consent_store, "close", None)
            if close_consents is not None:
                close_consents()


def _device_view(registry: DeviceRegistry, device: DeviceInfo) -> dict[str, Any]:
    """The public shape of a device.

    ``identity_id`` is deliberately absent: it is the handle the *server* uses to
    attribute an action, not something a client needs to name a device, and an
    identifier that only ever appears in an attacker-visible list is a identifier
    an attacker can aim at. Presence is reported from the heartbeat, so the
    ``online`` field the device asserted is never echoed back as fact.
    """
    return {
        "device_id": device.device_id,
        "name": device.name,
        "kind": device.kind.value,
        "platform": device.platform,
        "os_version": device.os_version,
        "agent_version": device.agent_version,
        "app_version": device.app_version,
        "arch": device.arch,
        "capabilities": list(device.capabilities),
        "online": registry.is_online(device),
        # C36: the heartbeat the dashboard reads as "last activity", and the
        # connection time kept apart from it so "it came back" is visible.
        "last_seen": device.last_seen.isoformat() if device.last_seen else None,
        "last_connected_at": (
            device.last_connected_at.isoformat() if device.last_connected_at else None
        ),
        "registered_at": (
            device.registered_at.isoformat() if device.registered_at else None
        ),
        "risk_ceiling": device.risk_ceiling.value,
        "enrolled": bool(device.identity_id),
    }


#: A single serialized event may not exceed this. Provider payloads already pass
#: through the safe result view, so this is a backstop against a future publisher
#: that forgets to bound itself -- a noisy actor must not be able to grow a phone's
#: buffer or the socket it reads from.
MAX_EVENT_BYTES = 16384

#: Bounds for ``POST /voiceos/guide``. The route answers a question *about* the
#: command list the page already shows, so it takes that list rather than keeping a
#: second copy of it here: one list, one source, nothing to drift.
GUIDE_MAX_PHRASES = 40
GUIDE_MAX_PHRASE_CHARS = 200

#: Bounds for ``POST /voiceos/arbitrate``. The body is a client's proposals, so it is
#: untrusted like any other: a plan with hundreds of roles or claims is either a
#: mistake or an attempt to make arbitration expensive, and neither is served.
ARENA_MAX_PROPOSALS = 9
ARENA_MAX_CLAIMS = 12
ARENA_MAX_STATEMENT_CHARS = 400
ARENA_MAX_EVIDENCE = 8


def _sse_frame(event: MeshEvent) -> str:
    """One SSE frame, with a resume cursor only where there is something to resume from.

    ``id:`` is how EventSource decides what to send in ``Last-Event-ID`` after a drop.
    Transient output is published live and deliberately never retained -- so handing it
    an id would make the next connection ask for a point in a timeline nothing can
    replay, and the safe fallback (replay the retained window) would then re-send
    everything the client already had.
    """
    head = "" if event.event_type == OUTPUT_EVENT_TYPE else f"id: {event.event_id}\n"
    return f"{head}event: {event.event_type}\ndata: {_event_json(event)}\n\n"


def _event_json(event: MeshEvent) -> str:
    """Serialize one event, refusing rather than truncating what does not fit.

    Most events are small and the cap below is a bound on a hostile or runaway
    payload. Whole-document output streams are the exception, and they are the reason
    this is not a plain ``if len > MAX: replace``: an element list is one JSON array,
    and a *cut* array does not parse, so a reader would draw an empty list beside a
    non-zero count -- the panel saying the tree held nothing when the wire simply
    chopped it. Those streams are delivered entire or replaced whole, exactly as
    :mod:`actionmesh.core.output` frames them, under the document budget that module
    owns. The two layers have to agree; a framing rule enforced at one layer only is
    enforced nowhere.

    The replacement keeps the identity fields and the stream name, so a client can
    still correlate the event and say *which* observation was refused instead of
    guessing from a payload-less event.
    """
    text = event.model_dump_json()
    stream = event.payload.get("stream") if isinstance(event.payload, dict) else None
    framing = (
        MAX_DOCUMENT_BYTES if stream in WHOLE_DOCUMENT_STREAMS else MAX_EVENT_BYTES
    )
    if len(text.encode("utf-8")) <= framing:
        return text
    replacement: dict[str, Any] = {
        "truncated": True,
        "reason": "event exceeded the size limit",
    }
    if event.event_type == OUTPUT_EVENT_TYPE:
        # Keep the shape ``execution.output`` consumers already expect, so the one
        # rendered by the client is the whole-document refusal path and not a stray
        # line in the program-output console.
        replacement = {
            "stream": stream,
            "node_id": event.payload.get("node_id"),
            "device_id": event.payload.get("device_id"),
            "sequence": event.payload.get("sequence"),
            "chunk": "",
            "truncated": True,
            "final": bool(stream in WHOLE_DOCUMENT_STREAMS),
        }
        if event.payload.get("reason"):
            replacement["reason"] = event.payload["reason"]
    safe = MeshEvent(
        event_id=event.event_id,
        event_type=event.event_type,
        timestamp=event.timestamp,
        execution_id=event.execution_id,
        action_id=event.action_id,
        actor=event.actor,
        payload=replacement,
    )
    return safe.model_dump_json()


def _build_consent_store() -> ConsentStore:
    """The consent ledger this process is allowed to keep.

    Consents are the user's standing decisions, and a decision that evaporates when
    the app restarts is not a decision -- it is a question the product asks again
    every launch with no way for the user to answer it. Where a durable VoiceOS store
    is configured the ledger goes beside it; without one (tests, a bare development
    process) it stays in memory, which is the honest default for a process that has
    nowhere to write.
    """
    from pathlib import Path

    from actionmesh.core.permissions import SQLiteConsentStore

    voiceos_db = os.getenv("ACTIONMESH_VOICEOS_DB", "").strip()
    if not voiceos_db:
        audit_db = os.getenv("ACTIONMESH_AUDIT_DB", "").strip()
        if audit_db:
            voiceos_db = str(Path(audit_db).with_name("voiceos.db"))
    if not voiceos_db:
        return ConsentStore()
    path = Path(voiceos_db).with_name("consents.db")
    try:
        return SQLiteConsentStore(path)
    except (OSError, sqlite3.Error):
        # An unwritable consent file must not turn into "every action is allowed"
        # and must not stop the app from starting: fall back to the in-memory ledger,
        # which fails closed exactly as before.
        return ConsentStore()


#: The shape of the HTTP surface this backend serves, as one integer. It moves only
#: when a route the desktop shell calls changes shape or disappears -- adding a route
#: or a response field does not move it. That makes it the useful half of a
#: compatibility check: a shell requiring contract 1 is satisfied by any backend that
#: still serves contract 1, whatever either side's release number happens to be.
_API_CONTRACT = 1


def create_app(
    engine: ExecutionEngine | None = None,
    consent_store: ConsentStore | None = None,
    audit: AuditLog | None = None,
    planner: Planner | None = None,
    devices: DeviceRegistry | None = None,
    identities: IdentityStore | None = None,
    pairing: PairingService | None = None,
    agent: LaptopAgent | None = None,
) -> FastAPI:
    """Create an API instance with injectable state for tests and deployments.

    Every event the engine publishes is sealed into ``app.state.audit``, so the
    service audits itself by default rather than only when someone remembers to
    opt in. Set ``ACTIONMESH_AUDIT_DB`` to persist the chain to SQLite; a
    persisted chain that does not verify **stops startup** instead of being
    silently inherited.
    """
    # Deployment mode is decided once, here, and validated: a production process that
    # is missing durable storage, a key, or a durable signing secret does not start.
    app_config = AppConfig.from_env()
    owned_store: SQLiteStore | None = None
    engine_was_injected = engine is not None
    if engine is None:
        registry = ActionRegistry.with_seeds()
        # Durable execution records only when the config names a file; development
        # keeps the in-memory ledger and pays nothing for it.
        policy_engine = PolicyEngine()
        store = (
            SQLiteStore(app_config.execution_db_path)
            if app_config.execution_db_path
            else None
        )
        engine = ExecutionEngine(
            registry, policy_engine, default_mock_providers(), store=store
        )
        # This app opened it, so this app is the one that has to close it: the durable
        # store is handed to the lifespan, same as the audit backend above. An injected
        # engine keeps its own store -- ownership does not move by being passed around.
        owned_store = store
    if audit is None:
        audit_path = app_config.audit_db
        if audit_path:
            # AuditLog.open() verifies the restored chain and refuses to start on
            # tampered history. The backend is closed on that failure path, so a
            # rejected store does not stay locked.
            #
            # ACTIONMESH_AUDIT_ANCHOR, when set, adds truncation detection: a
            # hash chain cannot notice that its own tail was deleted. It must
            # point somewhere the audit database cannot rewrite, or it buys
            # nothing.
            anchor_path = app_config.audit_anchor
            anchor = FileAuditAnchor(anchor_path) if anchor_path else None
            audit_backend = SqliteAuditBackend(audit_path)
            try:
                audit = AuditLog.open(audit_backend, anchor=anchor)
                if audit.prune(app_config.audit_max_records) and anchor is not None:
                    # Retention is the one *sanctioned* truncation. Without moving
                    # the anchor too, the next start would compare the retained
                    # chain against the pre-prune seal and refuse to start, reading
                    # the operator's own policy as an attack.
                    audit.seal()
            except Exception:
                audit_backend.close()
                raise
        else:
            audit_backend = None
            audit = AuditLog()
    else:
        # A caller-supplied log brings its own backend, if any.
        audit_backend = getattr(audit, "backend", None)
    # An injected engine may carry its own hub; only wire the ones that support it.
    attach = getattr(engine.events, "attach_audit", None)
    if callable(attach):
        attach(audit)
    # C35: the event timeline has to survive the process that wrote it, or a phone that
    # reconnects after a restart can read the verdict and nothing else. Same store the
    # records live in -- transient output is still not written, by the hub's own rule.
    keep_events = getattr(engine.events, "attach_store", None)
    if callable(keep_events) and owned_store is not None:
        keep_events(owned_store)
    app = FastAPI(title="ActionMesh API", version="AMP/1.0", lifespan=_lifespan)
    #: The deployment's standing policy, from the file an operator configured.
    #: Absent or unreadable is the fail-closed default — no rule, no action — and
    #: the reason is kept so the runtime route can say which it is.
    standing_policy, app.state.policy_note = _load_standing_policy(app_config)
    app.state.standing_policy = standing_policy
    # A run this process restores from the store resumes under the policy in force now,
    # not the one it was parked with. The engine asks here rather than keeping a copy, so
    # a policy changed between startup and a resume is still current.
    engine.current_policy = standing_policy
    app.state.engine = engine
    #: The execution store this app created itself, if any. `None` for an injected
    #: engine, whose store belongs to whoever injected it.
    app.state.execution_store = owned_store
    app.state.audit = audit
    #: Created here when ACTIONMESH_AUDIT_DB is set, so a shutdown handler or a
    #: test can release it. Ownership stays with whoever created it.
    app.state.audit_backend = audit_backend
    app.state.consent_store = consent_store if consent_store is not None else _build_consent_store()
    #: Whether this app opened the consent ledger. An injected one belongs to the
    #: caller, exactly like an injected engine, and is not closed here.
    app.state.consents_owned = consent_store is None
    #: Intent -> untrusted candidate plan. The default planner is deterministic
    #: and offline, exactly like the default mock providers.
    app.state.planner = planner if planner is not None else RuleBasedPlanner()
    app.state.intent_compiler = None
    #: VoiceOS (C34) — conversation and task state, kept apart from every
    # authority-bearing store. A session remembers what was asked and what the
    # executor reported. It holds no grants, and nothing reads it when a permission
    # is decided, because a conversation that could describe its own authority would
    # be a second policy engine.
    voiceos_db = os.getenv("ACTIONMESH_VOICEOS_DB", "").strip()
    if not voiceos_db and app_config.audit_db:
        voiceos_db = str(Path(str(app_config.audit_db)).with_name("voiceos.db"))

    def _voiceos_store() -> VoiceOsStore:
        # Opened on first VoiceOS turn, not on import: a server that never serves one
        # should not be holding a database handle, and a handle nobody owns is how a
        # suite stops being warning-clean.
        opened = getattr(app.state, "voiceos_store_instance", None)
        if opened is None:
            opened = VoiceOsStore(voiceos_db or ":memory:")
            app.state.voiceos_store_instance = opened
        return opened
    app.state.voiceos_orchestrator = Orchestrator(engine=engine)
    active_voice_runs: set[str] = set()
    #: C39 — automations. A sixth store family, beside the VoiceOS one and opened the
    #: same lazy way: a process that never touches an automation should not be holding
    #: a database handle. What it stores is *intent* (a name, a plan, a trigger) plus
    #: the record of what each occurrence actually did. It carries no grants field, so
    #: "an automation confers no permission" is a property of the shape, not a rule
    #: someone has to remember.
    automations_db = os.getenv("ACTIONMESH_AUTOMATIONS_DB", "").strip()
    if not automations_db and app_config.audit_db:
        automations_db = str(Path(str(app_config.audit_db)).with_name("automations.db"))

    def _automation_store() -> AutomationStore:
        opened = getattr(app.state, "automation_store_instance", None)
        if opened is None:
            try:
                opened = AutomationStore(automations_db or ":memory:")
            except sqlite3.Error as exc:
                # An unwritable automation file must not stop the service. Refusing to
                # start would take the whole product down over a feature nobody used
                # yet; falling back to memory means automations do not survive a
                # restart, which the store's own `mode` says out loud.
                app.state.automation_store_note = (
                    f"automations are not durable: {automations_db} could not be "
                    f"opened ({exc}); this process keeps them in memory only"
                )
                opened = AutomationStore(":memory:")
            else:
                app.state.automation_store_note = (
                    "" if automations_db else
                    "automations are not durable: no database path is configured, "
                    "so this process keeps them in memory only"
                )
            app.state.automation_store_instance = opened
        return opened

    app.state.automation_store_note = ""

    def _automation_runner() -> Runner:
        runner = getattr(app.state, "automation_runner_instance", None)
        if runner is None:
            runner = Runner(
                orchestrator=app.state.voiceos_orchestrator,
                save_session=_voiceos_store().save_session,
            )
            app.state.automation_runner_instance = runner
        return runner

    def _automation_scheduler() -> Scheduler:
        scheduler = getattr(app.state, "automation_scheduler_instance", None)
        if scheduler is None:
            scheduler = Scheduler(store=_automation_store(), runner=_automation_runner())
            app.state.automation_scheduler_instance = scheduler
        return scheduler

    app.state.automation_scheduler = _automation_scheduler

    def _automation_listener(event: object) -> None:
        """Turn a published outcome into an automation trigger, if one is waiting.

        Registered on the hub once, at startup. It runs inside whichever task called
        ``publish`` -- the executor, usually -- so it must not block: the actual work
        is a task of its own, and the event's own id is the run slot, so a redelivery
        or a second listen cannot start the run twice.
        """
        from actionmesh.voiceos.automation_scheduler import TRIGGERABLE_EVENTS

        event_type = str(getattr(event, "event_type", ""))
        if event_type not in TRIGGERABLE_EVENTS:
            return
        payload = getattr(event, "payload", None)
        state = str(payload.get("state", "")) if isinstance(payload, dict) else ""
        actor = str(getattr(event, "actor", "") or "")
        if not actor or actor == "system":
            # An event nobody is attributed for cannot own a workflow. Without this the
            # only workflows it could match are those of an actor literally named
            # "system", which nobody registered.
            return
        loop = asyncio.get_running_loop()
        event_id = str(getattr(event, "event_id", "") or "")
        timestamp = getattr(event, "timestamp", None)
        occurred_at = (
            timestamp.isoformat()
            if isinstance(timestamp, datetime)
            else ""
        )

        async def _fire() -> None:
            with suppress(Exception):
                await _automation_scheduler().on_event(
                    event_type,
                    event_id=event_id,
                    actor=actor,
                    state=state,
                    occurred_at=occurred_at,
                )

        task = loop.create_task(_fire(), name=f"automation-event:{event_id}")
        _background_tasks.add(task)
        task.add_done_callback(_background_tasks.discard)

    app.state.automation_listener = _automation_listener
    hub = getattr(engine, "events", None)
    add_listener = getattr(hub, "add_listener", None)
    if callable(add_listener):
        add_listener(_automation_listener)
    # C19 device plane. The identity store is the authority on *which machine* an
    # action ran on; the registry is presence. They are wired to the same store the
    # agent and pairing flows use, so an identity minted here is the one a credential
    # later binds to — not a second, disagreeing copy.
    #
    # C36: "identities survive restarts" is a property of the *deployment*, so the
    # durable stores are opened here whenever the process has a durable root to put
    # them beside, exactly as the VoiceOS store does. Development mode keeps the
    # in-memory pair and pays nothing. A caller that injected either store keeps
    # ownership of it — including the obligation to restore its own devices.
    app.state.identities_owned = False
    app.state.devices_owned = False
    if identities is not None:
        app.state.identities = identities
    elif app_config.audit_db:
        app.state.identities = SQLiteIdentityStore(
            str(Path(str(app_config.audit_db)).with_name("identities.db"))
        )
        app.state.identities_owned = True
    else:
        app.state.identities = IdentityStore()
        app.state.identities_owned = True
    if devices is not None:
        app.state.devices = devices
    elif app_config.audit_db:
        app.state.devices = SQLiteDeviceRegistry(
            str(Path(str(app_config.audit_db)).with_name("devices.db")),
            identities=app.state.identities,
            known_capability=engine.registry.has,
        )
        app.state.devices_owned = True
    else:
        app.state.devices = DeviceRegistry(
            identities=app.state.identities,
            known_capability=engine.registry.has,
        )
        app.state.devices_owned = True
    # C36 — the engine routes through this registry, whether it was injected or built
    # here. A graph addressed to a computer is only honour-able once the executor can
    # resolve that computer, and attaching it after the fact would leave a window in
    # which a named target was silently run locally.
    if not engine_was_injected:
        engine.devices = app.state.devices
    # C19 laptop agent: presence for this machine, enabled only when an operator
    # asks for it. A misconfigured boundary is a startup failure, not a quietly
    # reduced capability list — the difference between "this laptop has no
    # workspace" and "this laptop's workspace is elsewhere than you think".
    if agent is None and AgentConfig.enabled():
        try:
            config = AgentConfig.from_env()
        except AgentConfigError as exc:
            raise ValueError(f"agent configuration is invalid: {exc}") from exc
        agent = LaptopAgent(app.state.devices, config, events=engine.events)
    if agent is not None:
        # Only what the configuration opened is registered. A capability the operator
        # did not enable stays an unknown action, which is where the strongest
        # fail-closed boundary sits.
        register_device_actions(engine.registry, agent.config.advertise())
        # A real adapter goes *first*. The generic mock fallback answers for any action
        # whose provider field defaulted to "mock", so an adapter appended behind it
        # would never be consulted — and a real file write would be reported as a
        # simulated one that "succeeded". Specific beats general, and real beats
        # simulated, in that order.
        if not any(provider.name == PROVIDER for provider in engine.providers):
            workspace = (
                Workspace(
                    agent.config.workspace_root,
                    # The standing policy file is the deployment's authority. If an
                    # operator happens to keep it inside the workspace, no file capability
                    # may rewrite it — a model-generated edit that widened the rules would
                    # be privilege escalation through an ordinary edit. Denying the
                    # configured path is precise; it does not depend on the file's name.
                    extra_denied=_policy_protected_names(app_config, agent.config.workspace_root),
                )
                if agent.config.workspace_root
                else None
            )
            engine.providers.insert(
                0,
                LaptopProvider(
                    workspace,
                    command_policy=CommandPolicy.from_config(agent.config),
                    runner=CommandRunner(
                        max_concurrent=agent.config.max_concurrent,
                        timeout_s=agent.config.command_timeout_s,
                    ),
                    # Empty unless the operator opened a log directory; a launched child
                    # then writes there instead of to /dev/null.
                    log_dir=agent.config.log_dir,
                    # C35: the same durable store the records live in, so a restarted server can
                    # ask this agent what its executions actually dispatched.
                    ledger=getattr(engine, "store", None),
                    # C36: which registered computer this adapter *is*. Without this a
                    # graph addressed to this machine cannot be told apart from one
                    # addressed to a Windows box, and both would run here.
                    device_id=agent.config.device_id,
                    # C42: the browser drive socket main wrote at spawn, when the
                    # service was started by the Electron shell. Environment only:
                    # the socket path and a per-launch token, never a credential.
                    # A deployment started any other way has neither variable
                    # set, the config is unconfigured, and the browser answers
                    # ``unavailable`` honestly rather than dialling a dead path.
                    browser_bridge=browser_bridge_config_from_env(),
                ),
            )
            register_device_strategies(engine.verifier)
        # The machine this process runs on, for the same reason: routing needs to know
        # which resolved device the in-process providers serve.
        if not engine_was_injected:
            engine.local_device_id = agent.config.device_id
        agent.register()
        agent.heartbeat()
        app.state.agent = agent
        # Phase 2 Agent 3: wire the forget-cascade. DeviceRegistry.forget() now
        # clears the agent-side cached presence record so a forgotten device
        # cannot resurrect via a stale heartbeat (Agent 4 gap 1). The registry
        # was built before the agent existed, so the wiring is post-construction.
        if getattr(app.state.devices, "presence", None) is None:
            app.state.devices.presence = agent
    else:
        app.state.agent = None
    # The rule-based planner proposes only what this deployment can actually carry
    # out. A rule can name a phrasing whose action this build never registered, and
    # nothing downstream would notice until dispatch -- long after the user pressed
    # Run. The "what is my laptop running" rules are the ones that matters for: the
    # device actions exist only while an agent advertises them, so on a service with
    # no agent the sentence matches a capability nobody opened.
    #
    # The decline has to be *said*, though. A planner that silently drops the clause
    # leaves an empty plan, and the user gets the generic "I could not map that" --
    # which reads as a parsing failure when the real answer is "this machine has no
    # agent, so it cannot see its own processes". So the filter reports what it
    # dropped and why, and the reply layer can repeat it.
    #
    # It runs after the agent block on purpose: the registry is only final once
    # ``register_device_actions`` has seen the advertised capabilities. Only the
    # default planner is rebuilt; a caller that injected its own keeps whatever
    # filter it chose, and the engine still checks its contract.
    # Rebuilt rather than mutated so the filter is fixed at construction and nothing
    # that captured the earlier instance is left holding an unfiltered one.
    if planner is None:
        app.state.planner = RuleBasedPlanner(known_action=engine.registry.has)
    # The compiler annotates whichever planner is in force, and asks the registry
    # which capability a recognised request can actually be served by.
    app.state.intent_compiler = IntentCompiler(
        app.state.planner, available=engine.registry.has
    )

    #: C37 — the reasoning provider, resolved once at startup.
    #:
    #: The provider *object* is kept, not just its reason for failing: before C37
    #: only the note was retained, so even a correctly configured model was never
    #: consulted. The second element is user-visible text and empty when the model
    #: is live, so a note on someone's screen now means what it says.
    #: C41 — the desktop bridge, when this service was started by the Electron shell.
    #:
    #: The shell holds the API key in the OS keyring and makes the outbound call; this
    #: process gets a socket path and a per-launch token, and the token authorises
    #: "talk to that socket" — never "act as that provider". A deployment started any
    #: other way (the CLI, a test, a bare uvicorn) has neither variable set, so the
    #: bridge config is `None` and the planner behaves exactly as it did before C41.
    bridge_config = bridge_config_from_env()

    #: TS-5 — the ceiling every model call in this process's missions spends from.
    #:
    #: One root budget for the process, and every mission (one user request and
    #: everything done for it) gets a child *view* of it. A child shares the ledger by
    #: reference, so a helper spawned mid-mission cannot reset the count, and two
    #: helpers cannot each spend the full allowance. Limits come from the environment
    #: and default to unlimited: this is a guard an operator turns on, not a behaviour
    #: change forced on everyone. A malformed value is ignored rather than crashing
    #: the service, because a typo in one ceiling must not take the product down.
    def _num(name: str, default: float) -> float:
        raw = (os.getenv(name) or "").strip()
        if not raw:
            return default
        try:
            return max(0.0, float(raw))
        except ValueError:
            return default

    voiceos_mission = MissionBudget(
        MissionLimits(
            max_calls=int(_num("ACTIONMESH_VOICEOS_MAX_CALLS", 0)),
            max_tokens=int(_num("ACTIONMESH_VOICEOS_MAX_TOKENS", 0)),
            max_seconds=_num("ACTIONMESH_VOICEOS_MAX_SECONDS", 0.0),
            max_failures=int(_num("ACTIONMESH_VOICEOS_MAX_FAILURES", 0)),
        ),
        label="process",
    )
    app.state.voiceos_mission = voiceos_mission

    #: TS-2/TS-3 — the one place a model request is authorised before transmission.
    #:
    #: The switch is a process-wide singleton because its state is *observed behaviour*:
    #: circuit breakers and latency are only meaningful if every call to a provider
    #: reports to the same records. A per-request switch would forget a provider was
    #: failing the moment the previous request finished. It is charged to the mission
    #: above, so the ceiling covers every model call this process makes.
    voiceos_trust = TrustSwitch(mission=voiceos_mission)
    app.state.voiceos_trust = voiceos_trust

    voiceos_llm_config = llm_config_from_env()
    voiceos_provider, app.state.voiceos_llm_note = build_provider(
        voiceos_llm_config,
        # Only a registered action's name and description cross the wire; see
        # `build_catalogue`. The registry is static after startup, so describing it
        # once is enough and keeps the per-request payload small.
        catalog=build_catalogue(engine.registry.list()),
        bridge=bridge_config,
        switch=voiceos_trust,
    )
    # What `/voiceos/status` reports when it has no provider object to name.
    app.state.voiceos_llm_config = voiceos_llm_config
    app.state.voiceos_provider = voiceos_provider
    # The socket the desktop planner calls. Kept on state so the status route can ask it
    # what the shell actually has configured, rather than inferring from a construct.
    app.state.voiceos_bridge = bridge_config

    #: The mission store and coordinator. Created here, started by the lifespan, so an
    #: application that is merely constructed (a test, a CLI) does not begin observing
    #: resources — only a running service does.
    #:
    #: The store shares the profile's data directory with the other stores but keeps
    #: its own tables: a mission journal is the record of what the system did to
    #: somebody's machine, and clearing conversations must not delete it.
    # Beside the execution ledger when one is configured, so a deployment that persists
    # executions persists missions too; an in-memory deployment keeps both in memory.
    mission_db = (
        Path(str(app_config.execution_db_path)).with_name("missions.db")
        if app_config.execution_db_path
        else ":memory:"
    )
    try:
        app.state.mission_store = MissionStore(mission_db)
    except Exception as exc:
        # A store that will not open is a degraded runtime, not a failed startup: the
        # rest of the product still works, and the health route says what is wrong.
        app.state.mission_store = None
        app.state.mission_store_error = f"{type(exc).__name__}: {exc}"
    else:
        app.state.mission_store_error = ""
    #: SkillForge — governed, versioned wrappers over a workflow graph. Its own small
    #: store beside the mission one, opened the same way: a skill is a durable plan a
    #: person saved, and a deployment that persists missions persists skills too. The
    #: store holds descriptions only; running a skill still goes through `/execute`.
    skill_db = (
        Path(str(app_config.execution_db_path)).with_name("skills.db")
        if app_config.execution_db_path
        else ":memory:"
    )
    try:
        app.state.skill_store = SkillStore(skill_db)
    except Exception as exc:
        app.state.skill_store = None
        app.state.skill_store_error = f"{type(exc).__name__}: {exc}"
    else:
        app.state.skill_store_error = ""
    #: MCP — locally registered stdio servers and the operator's tool approvals. Its own
    #: small store beside the others; the manager is built later, once the laptop's
    #: command policy is known, so a server can be validated against that boundary. The
    #: store holds *configuration*, never authority: a discovered tool still has to be
    #: approved, and every invocation goes through the one execution pipeline.
    mcp_db = (
        Path(str(app_config.execution_db_path)).with_name("mcp.db")
        if app_config.execution_db_path
        else ":memory:"
    )
    try:
        app.state.mcp_store = McpServerStore(mcp_db)
    except Exception as exc:
        app.state.mcp_store = None
        app.state.mcp_store_error = f"{type(exc).__name__}: {exc}"
    else:
        app.state.mcp_store_error = ""
    # MCP manager: built only when this deployment can actually launch a child. The
    # command policy is the laptop's own capability boundary — the *same* one a terminal
    # action is measured against, so an MCP server command is allowlisted, argv-only and
    # contained exactly as a terminal command is. Without a laptop agent there is no such
    # boundary, so registration answers ``503`` rather than falling back to a looser one.
    # The manager never executes a tool itself: an approved tool becomes a definition the
    # existing registry/policy/executor dispatch, to a provider that calls the client.
    _mcp_policy_provider = next(
        (
            provider
            for provider in engine.providers
            if isinstance(provider, LaptopProvider) and provider.command_policy is not None
        ),
        None,
    )
    _mcp_command_policy = (
        _mcp_policy_provider.command_policy if _mcp_policy_provider is not None else None
    )
    if getattr(app.state, "mcp_store", None) is not None and _mcp_command_policy is not None:
        app.state.mcp_manager = McpManager(
            app.state.mcp_store,
            command_policy=_mcp_command_policy,
            engine=engine,
        )
    else:
        app.state.mcp_manager = None
    app.state.mission_coordinator = None
    app.state.mission_coordinator_error = ""
    app.state.mission_interval_s = float(
        (os.getenv("ACTIONMESH_MISSION_INTERVAL_S") or "15").strip() or 15
    )
    #: What the model may propose. A model-backed planner *wraps* the deterministic
    #: one rather than replacing it: every failure path answers from the rules and
    #: says so, so a request is never silently answered by a machine that stayed
    #: quiet. A deployment with no provider gets the rules alone, unchanged.
    voiceos_planner = build_planner(
        voiceos_provider, app.state.planner, engine.registry.has, definition_for=engine.registry.get
    )
    app.state.voiceos_planner = voiceos_planner
    #: C36 — the analyst, the object that explains a log the system actually read.
    #:
    #: A separate provider from the planner on purpose: they share a transport and a
    #: credential, but a plan is a *proposal* the pipeline validates and a diagnosis is
    #: *prose about evidence*. Keeping them separable means a deployment can have one,
    #: the other, or neither without either silently standing in for the other.
    voiceos_analyst, app.state.voiceos_analyst_note = build_analyst(
        llm_config_from_env(), bridge=bridge_config, switch=voiceos_trust
    )
    app.state.voiceos_analyst = voiceos_analyst
    app.state.voiceos_template_refusals = ()

    def _specialist_ask(switch: TrustSwitch) -> Any:
        """A model call for a specialist, routed exactly like a planning call.

        Returns ``None`` when no provider object exists, so the arena reports that it
        could not investigate instead of a role silently returning nothing. When one
        does exist, the call carries the specialist's system prompt *and the request*
        through the provider — and because the provider is the routed one, TrustSwitch
        classifies the text and the mission was charged before anything left.

        A refusal is reported as "could not", not raised: one specialist failing to
        reach a model must not abort a mission that other roles can still answer.
        """
        provider = getattr(app.state, "voiceos_provider", None)
        if provider is None:
            return None

        def ask(system: str, user: str) -> str | None:
            propose = getattr(provider, "propose", None)
            if not callable(propose):
                return None
            try:
                # The planner's provider returns a mapping; a specialist wants prose.
                # Sending the specialist's whole brief as the request keeps one code
                # path for routing, and the answer is read as text below.
                answer = propose(f"{system}\n\n{user}")
            except Exception:
                return None
            if isinstance(answer, Mapping):
                return json.dumps(dict(answer), ensure_ascii=False)
            return answer if isinstance(answer, str) else None

        return ask

    def _voiceos_reasoner(device_id: str = "") -> Reasoner:
        # Templates are re-read per turn on purpose: an operator editing their own
        # task file should see the next request use it, and a refused entry has to
        # surface rather than sit in a stale cache.
        source = load_templates(os.getenv("ACTIONMESH_VOICEOS_TASKS", "").strip() or None, engine.registry.has)
        app.state.voiceos_template_refusals = source.refusals
        return Reasoner(
            # C37: the model-backed planner when one is live, the rule-based planner
            # otherwise. Either way the plan is a proposal; this argument changes who
            # writes it, never what may be done with it.
            planner=app.state.voiceos_planner,
            known_action=engine.registry.has,
            templates=lambda: source.templates,
            # The selected computer is per-conversation, so it is passed in rather
            # than captured: a reasoner built once at startup would keep aiming at
            # whichever machine happened to be first.
            device_id=device_id,
            resolve=lambda name: resolve_target(app.state.devices, name, phrases=True),
            local_device_id=_voiceos_local_device_id,
            # The same compiler POST /plan uses, over the same planner, so a question
            # asked in conversation and a goal compiled by an API caller cannot
            # disagree about what is missing.
            compiler=app.state.intent_compiler,
            # AgentArena's specialists ask through the same routed provider the
            # planner uses, so a consultation is subject to the same privacy rules,
            # circuit breaker and mission ceiling as a planning call. Without a live
            # provider this is `None`, and the arena reports that it could not
            # investigate rather than inventing findings.
            specialist_ask=_specialist_ask(voiceos_trust),
            mission=voiceos_mission,
            definition_for=engine.registry.get,
        )

    app.state.voiceos_reasoner = _voiceos_reasoner
    # C19b/c credentials and pairing. Key material decides whether a pairing
    # survives a restart, so the server keeps hold of it and reports the answer
    # instead of letting a phone discover it.
    app.state.server_key = load_key()
    if pairing is not None:
        app.state.pairing = pairing
        # An injected service already owns its store; a second copy would disagree
        # with the first about which credentials exist.
        app.state.credentials = pairing.credentials
    else:
        def record_credential_event(
            event: str, subject: str, payload: dict[str, object]
        ) -> None:
            """Chain a credential lifecycle event. Same sink shape as pairing."""
            audit.append(
                kind="credential",
                actor="credentials",
                subject=subject,
                result=event,
                payload=payload,
            )

        credentials = CredentialStore(
            app.state.identities,
            key=app.state.server_key.material,
            consents=app.state.consent_store.grants_for,
            audit=record_credential_event,
        )

        def record_pairing_event(
            event: str, subject: str, payload: dict[str, object]
        ) -> None:
            """Chain a pairing event. Returns nothing on purpose.

            The pairing service is handed a sink, not a value-returning hook: an
            ``AuditLog.append`` result leaking back would invite a caller to treat a
            sealed record as part of the pairing decision, and it is not.
            """
            audit.append(
                kind="pairing",
                actor="pairing",
                subject=subject,
                result=event,
                payload=payload,
            )

        app.state.credentials = credentials
        # Phase 4 Agent 3 — credential cascade on forget: the registry revokes
        # live credentials when a device is forgotten, not just identity/presence.
        # Post-construction assignment (registry is built before credentials);
        # defensive so a registry without the slot can never break pairing.
        with suppress(Exception):
            app.state.devices.credentials = credentials
        app.state.pairing = PairingService(
            identities=app.state.identities,
            credentials=credentials,
            devices=app.state.devices,
            key=app.state.server_key.material,
            audit=record_pairing_event,
        )
    configured_key = app_config.api_key
    max_request_bytes = app_config.max_request_bytes
    # Watch-only, actor-bound tickets for the SSE/WS stream (see core.streaming).
    app.state.stream_tickets = StreamTicketStore()
    app.state.config = app_config
    # Process-local sliding-window limits on the auth-sensitive and resource-hungry
    # endpoints. Generous enough that a human at a phone never feels them; tight enough
    # that a script cannot spray pairing codes, mint tickets, or spawn executions.
    # Bounds are per app instance; a multi-process deployment enforces the same policy
    # at the proxy (see docs/deployment.md). ACTIONMESH_RATE_LIMIT=0 disables them for
    # tests and local development that needs to hammer its own server.
    rate_limiting_on = os.getenv("ACTIONMESH_RATE_LIMIT", "1").strip().lower() not in {
        "0",
        "false",
        "off",
    }
    limiters: dict[str, RateLimiter] = {
        "pairing_mint": RateLimiter(limit=10, window_s=60),
        "pair": RateLimiter(limit=20, window_s=60),
        "ticket": RateLimiter(limit=60, window_s=60),
        "execute": RateLimiter(limit=120, window_s=60),
        "approval": RateLimiter(limit=120, window_s=60),
        "cancel": RateLimiter(limit=60, window_s=60),
        "voiceos": RateLimiter(limit=60, window_s=60),
    }
    app.state.rate_limiters = limiters

    def _throttle(name: str, key: str) -> None:
        if rate_limiting_on and not limiters[name].allow(key):
            raise HTTPException(
                status_code=429,
                detail="too many requests; slow down",
                headers={"retry-after": "60"},
            )

    def _peer(request: Request) -> str:
        client = request.client
        return client.host if client is not None else "unknown"

    def _credential_key(request: Request) -> str:
        """Who to charge for a request: the credential it carries, else the peer."""
        credential = getattr(request.state, "credential", None)
        return credential.actor_id if credential is not None else _peer(request)

    @app.middleware("http")
    async def require_api_key(
        request: Request, call_next: Callable[[Request], Awaitable[Response]]
    ) -> Response:
        content_length = request.headers.get("content-length")
        if content_length is not None:
            try:
                too_large = int(content_length) > max_request_bytes
            except ValueError:
                return JSONResponse(status_code=400, content={"detail": "invalid content length"})
            if too_large:
                return JSONResponse(status_code=413, content={"detail": "request too large"})
        # C19b: a paired device presents its own credential. The shared API key,
        # when configured, still applies — a device token says *which* device sent
        # this, not that the port is open to the network.
        presented = request.headers.get("authorization", "")
        if presented:
            scheme, _, token = presented.partition(" ")
            if scheme.lower() != "bearer" or not token.strip():
                return JSONResponse(
                    status_code=401, content={"detail": "unsupported authorization"}
                )
            try:
                request.state.credential = app.state.credentials.authenticate(
                    token.strip()
                )
            except (CredentialError, IdentityError):
                # Authentication resolves through the identity store, so a revoked
                # *device* arrives here as an identity failure rather than a
                # credential one. Both answer identically: which one it was would tell
                # an attacker that a credential or device id they guessed is real.
                return JSONResponse(status_code=401, content={"detail": "unauthorized"})
        if configured_key and request.url.path != "/health":
            # The shared API key is the *owner control-plane* secret: it opens every
            # route. A scoped integration (Vantage, AI Studio) presents a Bearer
            # credential instead and must not be handed that superset. So a valid Bearer
            # credential satisfies authentication for the *integration surface only* —
            # `/vantage/v1/*` — where the route itself then enforces the credential and
            # the policy engine. Every other path still needs the API key, so a scoped
            # credential cannot reach the operator routes. An invalid Bearer never
            # reaches this point (it 401s above), so this cannot be used to skip the key
            # without a real, unexpired, unrevoked credential.
            bearer_ok_for_integration = (
                getattr(request.state, "credential", None) is not None
                and request.url.path.startswith("/vantage/v1/")
            )
            if not bearer_ok_for_integration:
                supplied_key = request.headers.get("x-api-key", "")
                if not hmac.compare_digest(supplied_key, configured_key):
                    return JSONResponse(status_code=401, content={"detail": "unauthorized"})
        response = await call_next(request)
        response.headers["X-Content-Type-Options"] = "nosniff"
        response.headers["X-Frame-Options"] = "DENY"
        response.headers["Referrer-Policy"] = "no-referrer"
        return response

    @app.get("/health")
    def health() -> dict[str, str]:
        return {"status": "ok", "protocol": "AMP/1.0"}

    @app.get("/ready")
    def ready() -> JSONResponse:
        """Readiness, kept distinct from liveness and from device connectivity.

        A server can be perfectly healthy with every laptop offline, so ``online_devices``
        is reported but never gates readiness. What does gate it is whether the state this
        process depends on is actually reachable: the durable execution store and the
        audit chain. Nothing here leaks key material or private paths.
        """
        store = app.state.engine.store
        execution_ready = True if store is None else bool(getattr(store, "healthy", lambda: True)())
        audit_ready = True
        try:
            _ = app.state.audit.head  # cheap: the backend answers and has a head
        except Exception:
            audit_ready = False
        registry: DeviceRegistry = app.state.devices
        online = sum(1 for device in registry.all_devices() if registry.is_online(device))
        is_ready = execution_ready and audit_ready
        return JSONResponse(
            status_code=200 if is_ready else 503,
            content={
                "status": "ready" if is_ready else "degraded",
                "mode": app_config.mode.value,
                "durable_execution": app_config.durable_execution,
                "durable_audit": app_config.durable_audit,
                "execution_ready": execution_ready,
                "audit_ready": audit_ready,
                "online_devices": online,
                # Which machine this service serves, when one declared itself. The
                # desktop shell addresses its screen requests by this id rather than
                # guessing a hostname: an execution naming a device nobody enrolled is
                # refused before policy runs, and a hardcoded id is wrong the moment an
                # operator names their laptop something else. Empty on a control plane
                # with no agent attached, which is an honest "I do not know".
                "local_device_id": _voiceos_local_device_id(),
                "profile_id": os.environ.get("ACTIONMESH_PROFILE_ID", ""),
                "profile_dir": os.path.realpath(os.environ.get("ACTIONMESH_PROFILE_DIR", "")),
                # What the desktop shell is talking to. The two are versioned
                # independently -- the shell ships an Electron release, the backend a
                # Python package -- so the shell needs to be able to say which pair it
                # is running, and refuse a pairing it was not built against.
                "backend_version": __version__,
                "protocol_version": PROTOCOL_VERSION,
                "api_contract": _API_CONTRACT,
                # Operator-facing policy state. A product that denies by default must
                # SAY it denies by default: this lets the shell explain that actions
                # need a configured policy, without exposing the rules themselves or
                # offering any way to set them here (setting them stays a file the
                # operator owns -- a body can never supply authority).
                "policy": _policy_status(app.state.standing_policy,
                                         getattr(app.state, "policy_note", "")),
            },
        )

    @app.get("/dashboard", response_class=HTMLResponse)
    def dashboard() -> str:
        return page()

    @app.get("/voice", response_class=HTMLResponse)
    def voice() -> str:
        """VoiceOS: a microphone on the existing pipeline, and nothing else.

        The page proposes through `/plan` and has no execution control at all, so it
        cannot run what it heard. Same boundary as every other surface: an API key, if
        configured, is required to reach it.
        """
        return voice_page()

    # -- installable-app support (C16/C17) --------------------------------
    # These make the dashboard installable to a phone's home screen. The PWA is
    # the zero-toolchain option; C17 also ships a native APK shell that loads the
    # same /dashboard.

    @app.get("/manifest.webmanifest")
    def webmanifest() -> dict[str, object]:
        return manifest()

    @app.get("/sw.js")
    def service_worker() -> Response:
        # Not under the API-key boundary in normal operation: a service worker
        # cannot present a custom header, and locking it out would simply stop
        # installability. It caches nothing sensitive.
        return Response(
            content=service_worker_source(),
            media_type="application/javascript",
            headers={"Cache-Control": "no-cache", "Service-Worker-Allowed": "/"},
        )

    @app.get("/icon.svg")
    def icon() -> Response:
        return Response(
            content=icon_svg(),
            media_type="image/svg+xml",
            headers={"Cache-Control": "public, max-age=86400"},
        )

    @app.get("/metrics")
    def metrics() -> dict[str, int]:
        return engine.metrics.snapshot()

    @app.get("/capabilities")
    def capabilities(provider: str | None = None) -> list[dict[str, Any]]:
        return [cap.model_dump() for cap in engine.registry.discover(provider=provider)]

    # -- devices (C19) ----------------------------------------------------
    #
    # Read, and revoke. There is deliberately **no** registration or heartbeat
    # route: presence is asserted by the agent that owns the laptop, and admission
    # of a remote controller is pairing's job (C19b). An HTTP endpoint that could
    # mark a device online, or enroll one, would let any client that reached the
    # port mint the principal that audit records then have to trust.

    @app.get("/devices")
    def devices_list() -> list[dict[str, Any]]:
        registry: DeviceRegistry = app.state.devices
        return [_device_view(registry, device) for device in registry.all_devices()]

    @app.get("/devices/{device_id}")
    def device_detail(device_id: str) -> dict[str, Any]:
        registry: DeviceRegistry = app.state.devices
        device = registry.devices.get(device_id)
        if device is None:
            raise HTTPException(status_code=404, detail="device not found")
        return _device_view(registry, device)

    @app.post("/devices/{device_id}/revoke")
    def device_revoke(
        request: Request, device_id: str, payload: dict[str, Any] | None = None
    ) -> dict[str, Any]:
        """Forget a device and revoke the identity it was bound to.

        The response for a stolen phone or a lost laptop. Both halves go together:
        deleting the presence record while leaving the identity live would keep the
        credential usable under a device the dashboard no longer shows.

        Revoking is destruction with a login attached, so a paired device may do it only
        to itself. The answer for "not yours" is the same 404 as for "not there": device
        ids are names the caller chose, so confirming which ones are enrolled is itself
        the leak.
        """
        caller = _record_scope(request)
        credential = getattr(request.state, "credential", None)
        if caller is not None and (
            credential is None or credential.device_id != device_id
        ):
            raise HTTPException(status_code=404, detail="device not found")
        registry: DeviceRegistry = app.state.devices
        device = registry.devices.get(device_id)
        if device is None:
            raise HTTPException(status_code=404, detail="device not found")
        identity_id = device.identity_id
        reason = str((payload or {}).get("reason", ""))[:200]
        try:
            forgotten = registry.forget(device_id)
        except IdentityError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc
        app.state.audit.append(
            kind="device",
            actor="api",
            subject=device_id,
            result="revoked" if forgotten else "not_found",
            reason=reason,
            payload={
                "identity_id": identity_id,
                "kind": device.kind.value,
                "capabilities": list(device.capabilities),
            },
        )
        return {"device_id": device_id, "revoked": forgotten, "identity_id": identity_id}

    # -- pairing (C19c) ---------------------------------------------------
    #
    # Minting a code is loopback-only; spending one is not. That asymmetry is the
    # design: the code is what a human reads off the laptop's screen, and the phone
    # is remote by definition.

    @app.post("/pairing/code")
    def pairing_code(request: Request, payload: dict[str, Any]) -> dict[str, Any]:
        """Mint a pairing code for an enrolled laptop, for display on its screen."""
        if not _is_local(request) and not _remote_pairing_allowed():
            raise HTTPException(
                status_code=403,
                detail=(
                    "pairing codes are issued on the laptop itself; open the "
                    "dashboard there, or set ACTIONMESH_ALLOW_REMOTE_PAIRING if the "
                    "laptop is reachable only through a relay you control"
                ),
            )
        device_id = payload.get("device_id")
        if not isinstance(device_id, str) or not device_id.strip():
            raise HTTPException(status_code=400, detail="device_id is required")
        _throttle("pairing_mint", f"{_peer(request)}:{device_id.strip()}")
        # The ceiling is chosen *here*, by whoever is standing at the laptop, and is
        # recorded on the code. `POST /pair` cannot set it: a limit the requester
        # picks is not a limit. LOW is the default, so asking for more is the visible
        # act — and the value is echoed back so the screen shows what is being granted.
        raw_risk = payload.get("max_risk", "low")
        try:
            ceiling = _enum(RiskLevel, raw_risk, "max_risk")
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc
        try:
            record, code = app.state.pairing.issue(device_id, max_risk=ceiling)
        except PairingError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc
        # The plaintext goes to this response and nowhere else: not to a log, not to
        # the audit chain (the pairing service screens it out), not to a query string.
        return {
            "code": format_code(code),
            "laptop_device_id": record.laptop_device_id,
            "expires_at": record.expires_at.isoformat(),
            "expires_in_s": max(
                0.0, (record.expires_at - record.created_at).total_seconds()
            ),
            "max_risk": record.max_risk.value,
            "pairing_durable": app.state.server_key.durable,
        }

    @app.post("/pairing/revoke")
    def pairing_revoke(request: Request) -> dict[str, Any]:
        """Burn every outstanding code. Reach for it after an unexpected prompt."""
        if not _is_local(request) and not _remote_pairing_allowed():
            raise HTTPException(status_code=403, detail="pairing codes are managed locally")
        return {"revoked": app.state.pairing.revoke_all()}

    @app.post("/pair")
    def pair(request: Request, payload: dict[str, Any]) -> dict[str, Any]:
        """Spend a pairing code for a device credential.

        The token appears in this response exactly once. There is no route that
        reads a credential back, and no ceiling can be requested: pairing admits a
        device, it does not authorize one. What the paired phone may later ask for
        is decided by the consent store and the policy engine, exactly as it is for
        any other actor.
        """
        # A coarse per-source cap on top of the pairing service's own per-code attempt
        # budget: the code budget stops guessing one code; this stops spraying many.
        _throttle("pair", _peer(request))
        try:
            credential, token, device = app.state.pairing.redeem(
                payload.get("code"),
                phone_device_id=str(payload.get("device_id", "")),
                actor_id=str(payload.get("actor_id", "")),
                phone_name=str(payload.get("name", "")),
            )
        except (PairingError, IdentityError, CredentialError) as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc
        return {
            "device_id": device.device_id,
            "actor_id": credential.actor_id,
            "credential_id": credential.credential_id,
            "token": token,
            "max_risk": credential.max_risk.value,
            "expires_at": credential.expires_at.isoformat()
            if credential.expires_at
            else None,
            "laptop_device_id": credential.label,
        }

    # -- MeshLink: the agent side of the mesh -------------------------------
    # Four routes make a paired device a *participant* rather than a controller.
    # Every one of them derives the device from the presented credential and never
    # from the request body: a device's identity is what its credential proves, so
    # a body field naming another device is not an argument, it is an attempt.

    def _agent_credential(request: Request) -> Credential:
        """The credential this request proved, or a uniform 401.

        A shared API-key caller (the desktop operator) has no device identity, and
        is refused here rather than silently treated as some device: "which computer
        is this" must never be guessed.
        """
        credential = getattr(request.state, "credential", None)
        if credential is None:
            raise HTTPException(status_code=401, detail="a device credential is required")
        return credential

    @app.post("/agents/register")
    def agent_register(request: Request, payload: dict[str, Any]) -> dict[str, Any]:
        """Admit the device this credential belongs to into the mesh registry.

        Admission is not authorization. This records that the device exists, what it
        is and what it can do; every later action still goes through the consent
        store and the policy engine like any other actor. The capabilities are what
        the device *says* it has, and they are stored as a claim to be checked
        against the action registry at dispatch time, not as a grant.
        """
        credential = _agent_credential(request)
        device_id = credential.device_id
        already_known = any(
            device.device_id == device_id for device in app.state.devices.all_devices()
        )
        if not already_known and app.state.devices.identities is None:
            raise HTTPException(status_code=409, detail="this deployment has no identity store")
        kind_raw = payload.get("kind", DeviceKind.LAPTOP.value)
        try:
            kind = DeviceKind(str(kind_raw))
        except ValueError as exc:
            raise HTTPException(status_code=422, detail="unsupported device kind") from exc
        if kind is DeviceKind.UNKNOWN:
            # UNKNOWN is the fail-closed default for a record that has not declared
            # itself. A device claiming it would be visible but never routable.
            raise HTTPException(status_code=422, detail="a registering agent must declare its kind")
        capabilities = payload.get("capabilities", [])
        if not isinstance(capabilities, list) or not all(
            isinstance(item, str) for item in capabilities
        ):
            raise HTTPException(status_code=422, detail="capabilities must be a list of names")
        # A capability this deployment does not implement cannot be advertised;
        # letting it through would promise work that can never be served.
        unknown = sorted(
            {name for name in capabilities if not engine.registry.has(name)}
        )
        if unknown:
            raise HTTPException(
                status_code=422,
                detail=f"unknown capability: {unknown[0]}",
            )
        info = DeviceInfo(
            device_id=device_id,
            name=str(payload.get("name", "") or device_id),
            kind=kind,
            platform=str(payload.get("platform", "")),
            os_version=str(payload.get("os_version", "")),
            agent_version=str(payload.get("agent_version", "")),
            arch=str(payload.get("arch", "")),
            capabilities=sorted(set(capabilities)),
            risk_ceiling=credential.max_risk,
        )
        # The registry refuses a device that has no bound identity, and it should:
        # an identity is what the audit trail attributes work to. A device that
        # paired already has one; a laptop running its own agent for the first time
        # does not, and enrolling it here mints the identity *for* it -- the same
        # credential-proven device, not a self-asserted one. A revoked identity is
        # not resurrected: revoke-then-enroll is deliberately two steps, and this
        # route does not perform the second one on someone's behalf.
        identities = app.state.devices.identities
        existing_identity = (
            identities.for_device(device_id) if identities is not None else None
        )
        if existing_identity is None:
            if identities is None:
                raise HTTPException(
                    status_code=409, detail="this deployment has no identity store"
                )
            device = app.state.devices.enroll(
                device_id=device_id,
                kind=kind,
                name=info.name,
                platform=info.platform,
                os_version=info.os_version,
                agent_version=info.agent_version,
                capabilities=info.capabilities,
                arch=info.arch,
                app_version=info.app_version,
                risk_ceiling=credential.max_risk,
            )
        elif existing_identity.revoked:
            raise HTTPException(
                status_code=409,
                detail="this device's identity was revoked; pair it again",
            )
        else:
            # The identity is the one the credential was issued against; carrying it
            # onto the record is what ties the audit trail to this device.
            info.identity_id = existing_identity.identity_id
            device = app.state.devices.register(info)
        app.state.devices.mark_connected(device_id)
        return {
            "device_id": device.device_id,
            "kind": device.kind.value,
            "capabilities": device.capabilities,
            "risk_ceiling": device.risk_ceiling.value,
            "online": app.state.devices.is_online(device),
        }

    @app.post("/agents/heartbeat")
    def agent_heartbeat(request: Request) -> dict[str, Any]:
        """Keep this device's presence current.

        Only the credential's own device is touched. Presence is what lets a
        controller show a device as reachable, and a device that stops beating turns
        offline by the registry's own staleness rule rather than by anyone deciding
        to say so.
        """
        credential = _agent_credential(request)
        try:
            device = app.state.devices.heartbeat(credential.device_id)
        except KeyError as exc:
            raise HTTPException(
                status_code=404, detail="this device is not registered in the mesh"
            ) from exc
        return {
            "device_id": device.device_id,
            "online": app.state.devices.is_online(device),
            "last_seen": device.last_seen.isoformat() if device.last_seen else None,
        }

    @app.post("/agents/claim")
    def agent_claim(request: Request, payload: dict[str, Any] | None = None) -> dict[str, Any]:
        """Take one queued action for this device, or report that there is none.

        This is the whole of remote dispatch. The control plane never opens a
        connection to an agent -- it may not -- so a device proves itself on the way
        in and takes work addressed to it. A claim is exactly-once: the node leaves
        the queue as it is handed over, so two agents cannot both be told to perform
        the same side effect.
        """
        credential = _agent_credential(request)
        body = payload or {}
        handoff = engine.claim_remote(
            credential.device_id,
            execution_id=str(body.get("execution_id", "") or ""),
            node_id=str(body.get("node_id", "") or ""),
        )
        if handoff is None:
            return {"claimed": False}
        return {
            "claimed": True,
            "execution_id": handoff.execution_id,
            "node_id": handoff.node_id,
            "action_id": handoff.action_id,
            "action_type": handoff.action_type,
            "parameters": handoff.parameters,
            # A cancellation that landed before the claim is delivered with the
            # work, so the agent does not start an action the operator already
            # stopped. It is advisory: the server still refuses a late completion.
            "cancel_requested": engine.is_cancelled(handoff.execution_id),
            # The action definition travels with the work so the agent runs the
            # version the control plane authorized rather than its own copy.
            "definition": _agent_action_definition(handoff.action_type),
        }

    def _agent_action_definition(action_type: str) -> dict[str, Any]:
        try:
            definition = engine.registry.get(action_type)
        except Exception:
            return {}
        return {
            "name": definition.name,
            "version": getattr(definition, "version", ""),
            "permissions": list(definition.permissions),
            "risk_level": definition.risk_level.value,
            "input_schema": dict(getattr(definition, "input_schema", {}) or {}),
        }

    @app.post("/agents/complete")
    def agent_complete(request: Request, payload: dict[str, Any]) -> dict[str, Any]:
        """Report what the agent did, for the execution it claimed.

        The report is *evidence*, never a verdict: the record is finalised with
        ``independently_verified: False`` and the action's own verification strategy
        still decides whether the intended state holds. A device may only complete a
        run it actually claimed.
        """
        credential = _agent_credential(request)
        execution_id = str(payload.get("execution_id", "") or "")
        if not execution_id:
            raise HTTPException(status_code=422, detail="execution_id is required")
        success = bool(payload.get("success"))
        result = payload.get("result")
        if result is not None and not isinstance(result, dict):
            raise HTTPException(status_code=422, detail="result must be an object")
        try:
            record = engine.complete_remote(
                credential.device_id,
                execution_id,
                success=success,
                result=result,
                error=str(payload.get("error", "") or ""),
            )
        except CancelledAfterClaim as exc:
            # 409, not 500 and not 200: the work was handed over and then cancelled,
            # so the honest answer is "your report cannot be recorded as the outcome".
            raise HTTPException(status_code=409, detail=str(exc)) from exc
        except KeyError as exc:
            raise HTTPException(status_code=404, detail=str(exc)) from exc
        return {
            "execution_id": record.execution_id,
            "state": record.state.value,
            "independently_verified": False,
        }

    @app.post("/plan")
    async def propose(payload: dict[str, Any]) -> dict[str, Any]:
        """Propose candidate actions from natural-language intent.

        This is the only endpoint model-shaped input reaches. It returns a
        *proposal*: nothing is authorized, approved or executed here. Send the
        plan to ``POST /execute`` to run it through the policy engine, where a
        CRITICAL-risk action still requires explicit user approval.
        """
        intent = payload.get("intent")
        if not isinstance(intent, str) or not intent.strip():
            raise HTTPException(status_code=400, detail="intent must be a non-empty string")
        # Use the model-backed planner when a provider is configured, exactly as the
        # VoiceOS turn does (``app.state.voiceos_planner`` wraps the deterministic rules).
        # Asking this route must answer the same question the voice layer would, rather
        # than silently falling back to the rules while a model is available. The
        # wrapper falls back to the rules and says so on every failure path, so a reply
        # is never invented; a deployment with no provider keeps the deterministic plan.
        voiceos_planner = getattr(app.state, "voiceos_planner", None)
        planner = voiceos_planner if voiceos_planner is not None else app.state.planner
        # A model-backed plan may be one blocking HTTPS call. Await it off the event loop
        # (plan_async runs it in a worker thread) so a slow model cannot stall every other
        # request. ``LlmPlanner.plan`` itself refuses to dial on the loop, so calling it
        # directly here would silently answer deterministically; awaiting plan_async is
        # what lets this route actually use the configured model. The deterministic
        # planner has no async sibling and needs none (it never dials).
        plan_async = getattr(planner, "plan_async", None)
        proposed = await plan_async(intent) if plan_async is not None else planner.plan(intent)
        body: dict[str, Any] = {
            "intent": proposed.intent,
            "actions": [action.as_dict() for action in proposed.actions],
            "notes": list(proposed.notes),
        }
        # The compiled form is additive: it says what success looks like and what is
        # missing, and it is the only place a caller learns that a request it sent is
        # answerable with a question rather than a plan. It authorizes nothing, exactly
        # like the action list beside it.
        compiler = app.state.intent_compiler
        if compiler is not None:
            body["goal"] = compiler.compile(intent).as_dict()
        return body

    @app.post("/execute")
    async def execute(request: Request, payload: dict[str, Any]) -> dict[str, Any]:
        credential = getattr(request.state, "credential", None)
        _throttle(
            "execute",
            credential.actor_id if credential is not None else _peer(request),
        )
        try:
            graph = _validated_graph(payload.get("graph"))
            # The deployment's standing policy, never one this body supplied. A caller
            # that writes its own `allow` rules is authorizing itself; the grants the
            # actor holds are what authorize an action, and the policy decides how.
            context = _context(
                payload,
                app.state.consent_store,
                credential=getattr(request.state, "credential", None),
                credentials=app.state.credentials,
                policy=app.state.standing_policy,
            )
            result = await engine.execute(graph, context)
        except (GraphError, TypeError, ValueError, KeyError) as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc
        return result.to_dict()

    @app.get("/executions/{execution_id}")
    def execution(request: Request, execution_id: str) -> dict[str, Any]:
        record = engine.record(execution_id)
        scope = _record_scope(request)
        if record is None or (scope is not None and record.actor_id != scope):
            # One answer for "never existed" and "exists, not yours": the difference
            # would tell a caller which execution ids are real.
            raise HTTPException(status_code=404, detail="execution not found")
        return record.model_dump()

    @app.get("/executions")
    def executions(request: Request, limit: int = 25) -> list[dict[str, Any]]:
        if limit < 1 or limit > 100:
            raise HTTPException(status_code=400, detail="limit must be between 1 and 100")
        scope = _record_scope(request)
        records = engine.records()
        if scope is not None:
            records = [record for record in records if record.actor_id == scope]
        return [record.model_dump() for record in records[:limit]]

    def _stream_principal(
        *, is_local: bool, ticket: str | None, credential: Credential | None
    ) -> tuple[str | None, bool]:
        """Resolve who a stream is scoped to, and whether the caller is denied.

        Returns ``(actor, denied)``. A ticket or bearer credential pins the stream to
        that actor and nothing can widen it. **A caller that presents neither is the
        operator only if it is on the machine the server runs on** -- the loopback
        boundary is enforced here, on the server, not in the page's JavaScript. A
        remote client that has no credential (a phone whose token was just rejected and
        cleared) is denied outright; losing a credential can never silently upgrade a
        client to the unscoped operator view.
        """
        if ticket:
            actor = app.state.stream_tickets.resolve(ticket)
            return (actor, actor is None)
        if credential is not None:
            return (credential.actor_id, False)
        if is_local:
            return (None, False)
        return (None, True)

    def _record_scope(request: Request) -> str | None:
        """Whose records this caller may read. ``None`` is the machine's own operator.

        This is the stream's rule and no other, on purpose: a boundary expressed twice
        is two boundaries, and they drift. Reading an execution record discloses the
        same metadata the stream would have -- the action types, the states, the paths a
        run touched -- so a phone that cannot *watch* another device's execution must
        not be able to fetch it either.
        """
        actor, denied = _stream_principal(
            is_local=_is_local(request),
            ticket=None,
            credential=getattr(request.state, "credential", None),
        )
        if denied:
            raise HTTPException(
                status_code=401,
                detail=(
                    "this request has to come from the laptop itself, or carry a "
                    "paired device's credential"
                ),
            )
        return actor

    @app.get("/events/stream-ticket")
    def stream_ticket(request: Request) -> dict[str, Any]:
        """Exchange a device credential for a short-lived, watch-only ticket.

        An ``EventSource`` cannot send an ``Authorization`` header, so this is how a
        paired phone authenticates its stream without the long-lived credential ever
        appearing in a URL, a referrer header, or a proxy log.
        """
        credential = getattr(request.state, "credential", None)
        if credential is None:
            raise HTTPException(
                status_code=401,
                detail="a device credential is required to watch the stream",
            )
        _throttle("ticket", credential.actor_id)
        token, ttl = app.state.stream_tickets.mint(credential.actor_id)
        return {"ticket": token, "expires_in_s": ttl, "actor": credential.actor_id}

    @app.get("/events")
    async def events(
        request: Request,
        execution_id: str | None = None,
        ticket: str | None = None,
    ) -> StreamingResponse:
        credential = getattr(request.state, "credential", None)
        principal, denied = _stream_principal(
            is_local=_is_local(request), ticket=ticket, credential=credential
        )
        if denied:
            raise HTTPException(
                status_code=401,
                detail="this stream requires a device credential or a valid ticket",
            )
        allow = None if principal is None else (lambda event: event.actor == principal)
        # ``Last-Event-ID`` is sent by EventSource automatically on reconnect, so a
        # phone that dropped resumes exactly where it left off instead of replaying
        # -- or missing -- the window it was asleep through. It narrows history; it
        # never authorizes anything.
        since = request.headers.get("last-event-id")

        async def stream() -> AsyncIterator[str]:
            async for event in engine.events.subscribe(
                execution_id, allow=allow, since_event_id=since
            ):
                yield _sse_frame(event)

        return StreamingResponse(stream(), media_type="text/event-stream")

    @app.websocket("/ws/events")
    async def websocket_events(
        websocket: WebSocket,
        execution_id: str | None = None,
        ticket: str | None = None,
    ) -> None:
        # A WebSocket handshake bypasses the HTTP middleware, so authentication is
        # redone here, with the same rule as ``/events``: a credential or a valid
        # ticket scopes the stream; a caller with neither is the operator only over
        # loopback, and is denied from anywhere else.
        client = websocket.client
        is_local = client is not None and client.host in _LOCAL_HOSTS
        supplied_key = websocket.headers.get("x-api-key", "")
        key_ok = not configured_key or hmac.compare_digest(supplied_key, configured_key)
        principal: str | None = None
        authenticated = False
        presented = websocket.headers.get("authorization", "")
        if ticket:
            resolved = app.state.stream_tickets.resolve(ticket)
            if resolved is not None:
                principal = resolved
                authenticated = True
        elif presented:
            scheme, _, token = presented.partition(" ")
            try:
                if scheme.lower() != "bearer" or not token.strip():
                    raise CredentialError("unsupported authorization")
                principal = app.state.credentials.authenticate(token.strip()).actor_id
                authenticated = True
            except (CredentialError, IdentityError):
                authenticated = False
        if not authenticated and (not is_local or not key_ok):
            # Remote-and-anonymous, or a protected port without the key: never the
            # operator view. This is the loopback boundary, enforced server-side.
            await websocket.close(code=1008)
            return
        await websocket.accept()
        allow = None if principal is None else (lambda event: event.actor == principal)
        since = websocket.query_params.get("last_event_id") or websocket.headers.get(
            "last-event-id"
        )
        try:
            async for event in engine.events.subscribe(
                execution_id, allow=allow, since_event_id=since
            ):
                await websocket.send_json(json.loads(_event_json(event)))
        except WebSocketDisconnect:
            return

    @app.get("/approvals")
    def approvals_pending(request: Request) -> list[dict[str, Any]]:
        """Executions stopped for a human, and the ids they are waiting on.

        Needed because action ids are minted by the server and never accepted from a
        request body. A client that saw `waiting_permission` cannot name the action it
        means to approve unless the server says which one it asked about.

        Scoped to the caller: an approval entry carries the action's **parameters**,
        which is the message body, the file path, the command line. Handing those to a
        different device is a disclosure, not a to-do list.
        """
        scope = _record_scope(request)
        waiting = engine.awaiting_approval()
        if scope is None:
            return waiting
        return [entry for entry in waiting if entry.get("actor") == scope]

    @app.post("/approvals")
    async def approval(http_request: Request, payload: dict[str, Any]) -> dict[str, Any]:
        _throttle("approval", _peer(http_request))
        action_id = payload.get("action_id")
        status = payload.get("status", "pending")
        if not isinstance(action_id, str) or not action_id.strip():
            raise HTTPException(status_code=400, detail="action_id is required")
        if status not in {"pending", "approved", "rejected", "expired"}:
            raise HTTPException(status_code=400, detail="invalid approval status")
        scope = _record_scope(http_request)
        if scope is not None:
            # The decision is the human-in-the-loop, so whose human it was is the whole
            # question: without this, any paired phone could approve another actor's
            # parked action and be handed back their resumed record.
            owner = next(
                (
                    entry.get("actor")
                    for entry in engine.awaiting_approval()
                    if any(
                        candidate.get("action_id") == action_id
                        for candidate in entry.get("actions", [])
                    )
                ),
                None,
            )
            if owner is None:
                raise HTTPException(
                    status_code=404, detail="no waiting action has that id"
                )
            if owner != scope:
                raise HTTPException(
                    status_code=403, detail="that action is not yours to decide"
                )
        request = ApprovalRequest(
            action_id=action_id,
            action_type=str(payload.get("action_type", "")),
            summary=str(payload.get("summary", "")),
            status=status,
        )
        recorded = engine.submit_approval(request)
        out: dict[str, Any] = recorded.model_dump()
        execution_id = payload.get("execution_id")
        if isinstance(execution_id, str) and execution_id.strip():
            # Resuming is only offered for an execution that is actually waiting, and
            # the approval is still matched on `action_id` at dispatch: approving some
            # other action in the graph changes nothing here.
            waiting = {item["execution_id"]: item for item in engine.awaiting_approval()}
            if execution_id not in waiting:
                raise HTTPException(
                    status_code=409,
                    detail="execution is not awaiting approval",
                )
            if status == "rejected" and any(
                candidate.get("action_id") == action_id
                for candidate in waiting[execution_id]["actions"]
            ):
                store = getattr(app.state, "mission_store", None)
                # Rejecting an ordinary parked action is unchanged. Rejecting a repair
                # also closes its binding, and does so one-shot, so two rejects cannot
                # both act on a decision that only needed taking once.
                if (
                    store is not None
                    and hasattr(store, "action_binding")
                    and store.action_binding(action_id) is not None
                ):
                    decided = store.claim_action_decision(
                        action_id, decision="rejected", now=time.time()
                    )
                    if not decided[0]:
                        raise HTTPException(status_code=409, detail=decided[1])
                    # A rejected approval must not leave the run advertised, or a later
                    # approval would resume a decision the person already declined.
                    engine.forget_pending(execution_id)
                    return out
                engine.request_cancel(execution_id)
            # A parked action may be an autonomous repair. Resuming it here would
            # otherwise produce the consequential effect without anyone re-checking
            # whether the mission that proposed it is still allowed to act — an
            # approval is a decision about one operation, not a licence that outlives
            # the mission's own state.
            store = getattr(app.state, "mission_store", None)
            bound = False
            if status == "approved":
                bound = (
                    store is not None
                    and hasattr(store, "action_binding")
                    and store.action_binding(action_id) is not None
                )
                # Claim the one decision this action may receive *before* anything runs.
                # Two concurrent approvals of the same repair both reach this line; the
                # store lets exactly one through, so it cannot be dispatched twice. An
                # ordinary action has no binding, so its path is untouched.
                if bound and store is not None:
                    allowed, why = store.claim_action_decision(
                        action_id, decision="approved", now=time.time()
                    )
                    if not allowed:
                        raise HTTPException(status_code=409, detail=why)
                try:
                    refusal = _recovery_resume_refusal(
                        action_id, store, pending=engine.pending_graph(execution_id),
                        services=project_goal_store,
                    )
                    if not refusal and bound and store is not None:
                        binding = store.action_binding(action_id) or {}
                        refusal = _resume_authorization_refusal(
                            app, action_id, str(binding.get("mission_id") or ""), {},
                        )
                except Exception:
                    refusal = "the repair could not be revalidated, so it was not resumed"
                if refusal:
                    # The decision was claimed but the repair may not run. The two halves
                    # must agree: un-claiming the decision while dropping the parked run
                    # would release the approval and leave nothing to resume, and keeping
                    # both would leave a run advertising an approval that can never
                    # happen. The parked run goes, so the binding stays closed as
                    # `refused` — a decision was attempted and refused, and no later
                    # approval of the same action may resurrect it.
                    if bound and store is not None:
                        with contextlib.suppress(Exception):
                            store.refuse_action_decision(action_id, now=time.time())
                    engine.forget_pending(execution_id)
                    raise HTTPException(status_code=409, detail=refusal)
            resumed = await engine.resume(execution_id)
            if resumed is not None:
                out["execution"] = resumed.to_dict()
            # A resumed repair has performed its effect. Record that on its attempt, then
            # re-observe independently: the execution reporting success is not a verdict
            # about the resource, and closing the attempt without looking would let the
            # mission keep treating a broken service as repaired.
            if store is not None and status == "approved" and bound:
                mission_id = ""
                with contextlib.suppress(Exception):
                    mission_id = store.settle_attempt_for_action(
                        action_id, state="verifying", detail="the approved repair was dispatched",
                        now=time.time(),
                    )
                # The start-up grace starts HERE, at the moment the effect is
                # dispatched — not when the reconciler later notices. A service that was
                # just launched is not yet healthy, and without the window the very next
                # scheduler cycle saw the violation and proposed a second repair for the
                # same fault: two attempts and two process launches for one failure.
                if mission_id:
                    grace = float(getattr(app.state, "mission_readiness_s", 0.0) or 0.0)
                    marker = getattr(store, "mark_readiness_deadline", None)
                    if grace > 0 and callable(marker):
                        with contextlib.suppress(Exception):
                            marker(mission_id, at=time.time() + grace)
                if mission_id:
                    app.state.mission_resumes_pending = [
                        *getattr(app.state, "mission_resumes_pending", []),
                        mission_id,
                    ]
        return out

    @app.post("/consents")
    def consent(request: Request, payload: dict[str, Any]) -> dict[str, Any]:
        scope = payload.get("scope")
        if not isinstance(scope, str) or not scope.strip():
            raise HTTPException(status_code=400, detail="scope is required")
        # Consent is the human's act. A device may record one for the actor its
        # credential already names; naming someone else's actor is the operator's act,
        # and the operator -- having no actor of its own -- must say who it means.
        caller = _record_scope(request)
        named = payload.get("actor_id")
        if caller is None:
            if not isinstance(named, str) or not named.strip():
                raise HTTPException(status_code=400, detail="actor_id is required")
            actor_id = named.strip()
        else:
            if isinstance(named, str) and named.strip() and named.strip() != caller:
                raise HTTPException(
                    status_code=403,
                    detail="a device may only record its own consent",
                )
            actor_id = caller
        try:
            record = app.state.consent_store.grant(
                Consent(
                    scope=scope,
                    granted_by=actor_id,
                    reason=str(payload.get("reason", "")),
                    max_risk=_enum(RiskLevel, payload.get("max_risk", "high"), "max_risk"),
                )
            )
        except (TypeError, ValueError) as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc
        return record.model_dump()

    @app.delete("/consents/{scope}")
    def revoke_consent(request: Request, scope: str, actor_id: str | None = None) -> dict[str, Any]:
        """Withdraw a standing consent.

        Revoking is the *safe* direction, so it is deliberately not gated the way
        granting is: there is no authority to gain by removing a permission. The
        actor is still named -- a device withdraws only its own, and an operator
        says whose -- so one client cannot strip another's ability to work.
        """
        caller = _record_scope(request)
        if caller is None:
            if not actor_id or not actor_id.strip():
                raise HTTPException(status_code=400, detail="actor_id is required")
            wanted = actor_id.strip()
        else:
            if actor_id and actor_id.strip() and actor_id.strip() != caller:
                raise HTTPException(
                    status_code=403, detail="a device may only revoke its own consent"
                )
            wanted = caller
        store = app.state.consent_store
        owned = [record for record in store.consents(scope) if record.granted_by == wanted]
        if not owned:
            raise HTTPException(status_code=404, detail="no such consent for that actor")
        # The actor is named on the removal itself: a scope two actors happen to hold
        # must not lose the other's grant when this one withdraws.
        removed = store.revoke(scope, granted_by=wanted)
        return {"scope": scope, "revoked": removed}

    @app.get("/consents")
    def consents(request: Request, actor_id: str | None = None) -> list[dict[str, Any]]:
        caller = _record_scope(request)
        if caller is None:
            # The operator reads on behalf of whoever it names and has no actor of its
            # own to fall back to, so for it the name stays required.
            if not actor_id or not actor_id.strip():
                raise HTTPException(status_code=400, detail="actor_id is required")
            wanted = actor_id.strip()
        else:
            # A device's credential already says whose consents these are. It may repeat
            # that name, and it may not ask for anyone else's.
            if actor_id and actor_id.strip() and actor_id.strip() != caller:
                raise HTTPException(
                    status_code=403, detail="a device may only read its own consents"
                )
            wanted = caller
        return [
            record.model_dump()
            for record in app.state.consent_store.consents()
            if record.granted_by == wanted
        ]

    @app.post("/executions/{execution_id}/cancel")
    def cancel(request: Request, execution_id: str) -> dict[str, str]:
        scope = _record_scope(request)
        record = engine.record(execution_id)
        if record is None or (scope is not None and record.actor_id != scope):
            # Stopping someone else's run is a denial of service with a polite name.
            raise HTTPException(status_code=404, detail="execution not found")
        _throttle("cancel", scope or _peer(request))
        # C35: addressed at the execution, not at whichever task happens to hold it. The
        # flag goes on the durable record and the process that owns the run acts on it --
        # so a Cancel from a different request, or a different server, has the same
        # effect as one from the request that started the work.
        answer = engine.request_cancel(execution_id)
        # ``requested``, not ``cancelled``: the executor notices at its next await, and
        # a control plane that announces an outcome before it happened is the pattern
        # this whole platform exists to remove.
        status = (
            "requested"
            if answer["recorded"]
            else ("already_requested" if answer["already_requested"] else answer["reason"])
        )
        return {"execution_id": execution_id, "status": status}

    @app.get("/audit")
    def audit_trail(request: Request, limit: int = 25) -> dict[str, Any]:
        if limit < 1 or limit > 1000:
            raise HTTPException(
                status_code=400, detail="limit must be between 1 and 1000"
            )
        scope = _record_scope(request)
        chain = app.state.audit.verify()
        records = app.state.audit.records[-limit:] if scope is None else [
            entry for entry in app.state.audit.records if entry.actor == scope
        ][-limit:]
        return {
            "chain": {
                "ok": chain.ok,
                "records": chain.records,
                "broken_at": chain.broken_at,
                "problem": chain.problem,
            },
            "head": app.state.audit.head,
            "records": [r.model_dump() for r in records],
        }

    @app.get("/audit/verify")
    def audit_verify() -> dict[str, Any]:
        chain = app.state.audit.verify()
        return {
            "ok": chain.ok,
            "records": chain.records,
            "broken_at": chain.broken_at,
            "problem": chain.problem,
            "head": app.state.audit.head,
        }

    # -- VoiceOS conversation and task sessions (C34) ----------------------
    #
    # Thin routes on purpose: understand, store, and hand execution to the engine
    # through the *same* context builder every other write path uses. A session can
    # never carry more authority than the credential that pressed run, because it does
    # not carry any of its own.

    def _voiceos_local_device_id() -> str:
        """The machine this control service actually serves.

        Only a *declared* id counts — the engine's own, or the one a real agent
        adapter carries. A device record that merely resembles this host is not
        proof, so a service with no agent attached returns ``""`` and says so.
        """
        engine = app.state.engine
        declared = str(getattr(engine, "local_device_id", "") or "")
        if declared:
            return declared
        for provider in getattr(engine, "providers", ()):
            device_id = str(getattr(provider, "device_id", "") or "")
            if device_id:
                return device_id
        return ""

    def _voiceos_default_target() -> TargetChoice:
        return default_target(app.state.devices, _voiceos_local_device_id())

    def _voiceos_selected_target(conversation: Conversation) -> TargetChoice:
        """The conversation's selected computer, re-validated from the registry.

        Re-validated, not remembered: a device revoked since it was selected must
        not keep being named as the target of new work.
        """
        if not conversation.device_id:
            return _voiceos_default_target()
        choice = targeting_current(app.state.devices, conversation.device_id)
        if choice.resolved:
            return choice
        # A stale selection is reported, not silently replaced by the default.
        return TargetChoice(reason=choice.reason)

    def _voiceos_remember_target(conversation: Conversation, target: str) -> None:
        conversation.device_id = target
        for step in (conversation.active_session.steps if conversation.active_session else ()):
            if not step.device_id:
                step.device_id = target

    def _voiceos_actor(request: Request, payload: dict[str, Any]) -> str:
        """Whose session this is — the same precedence the execution path uses.

        A GET has no body, so the local operator view names its actor in `actor_id`
        instead — the same convention `/consents` already uses. A credential never
        reads its identity from either: the credential *is* the identity.
        """
        credential = getattr(request.state, "credential", None)
        if credential is not None:
            claimed = payload.get("actor")
            if claimed is not None:
                named = validate_identity(claimed)
                if named is not None and named.id != credential.actor_id:
                    raise HTTPException(
                        status_code=403,
                        detail="a paired device cannot speak for another actor",
                    )
            claimed = request.query_params.get("actor_id")
            if claimed is not None and claimed != credential.actor_id:
                raise HTTPException(
                    status_code=403,
                    detail="a paired device cannot speak for another actor",
                )
            return credential.actor_id
        _, denied = _stream_principal(is_local=_is_local(request), ticket=None, credential=None)
        if denied:
            raise HTTPException(
                status_code=401,
                detail="this request has to come from the laptop itself, or carry a credential",
            )
        requested = validate_identity(payload.get("actor"))
        if requested is not None:
            return requested.id
        query_actor = (request.query_params.get("actor_id") or "").strip()
        return query_actor or "voiceos-local"

    def _voiceos_load(session_id: str, actor: str | None) -> TaskSession:
        session = _voiceos_store().get_session(session_id)
        # One answer for "never existed" and "exists, not yours", exactly as with
        # execution records: the difference would confirm which ids are real.
        if session is None or (actor is not None and session.actor_id != actor):
            raise HTTPException(status_code=404, detail="session not found")
        return session

    def _diagnosis_body(
        result: Any, *, computer: str = "", step: Any = None
    ) -> dict[str, Any]:
        """The diagnosis response: the facts first, the prose second.

        ``analysis`` is the machine-readable record (evidence, status, the model that
        spoke and what was redacted); ``description`` is the one sentence a person
        reads. A client that renders only the sentence still gets the evidence in it,
        because :func:`describe` always leads with what was read.
        """
        out = result.to_dict()
        out["description"] = describe(result, computer=computer)
        out["computer"] = computer
        # Which authorised read this came from — the useful half of "where did this
        # come from?" — and never the log itself, which is not in this response or the
        # store at all.
        out["source"] = {
            "step": step.index if step is not None else None,
            "label": step.label if step is not None else "",
            "execution_id": step.execution_id if step is not None else "",
            "process_id": str((step.parameters or {}).get("process_id") or "")
            if step is not None
            else "",
        }
        # Why the answer is what it is when it was not a diagnosis: "no credential is
        # configured" and "the model's answer was refused" are different problems, and
        # a user fixing one must not be sent to look at the other.
        if result.status == "diagnosed":
            out["analyst"] = ""
        else:
            out["analyst"] = " ".join(
                part
                for part in (str(app.state.voiceos_analyst_note or ""), *result.notes)
                if part
            )
        return out

    def _mission_project_exists() -> Callable[[str], bool]:
        """Whether a project id names a project this process actually holds.

        A closed-over lookup reads the store at call time, so it sees a project created
        while the app is running and forgets one that was removed -- the question is
        "does this project exist now", answered from the source of truth.
        """
        store = getattr(app.state, "project_goal_store", None)

        def exists(project_id: str) -> bool:
            if store is None:
                return False
            return store.get_project(project_id) is not None

        return exists

    @app.post("/voiceos/missions")
    def missions_create(request: Request, payload: dict[str, Any]) -> dict[str, Any]:
        """Create a persistent mission, directly or from a typed template. Local only.

        A mission names an objective, a resource and how far it may go on its own. It
        carries **no** authority of its own: a body with `grants` or `permissions` is
        refused, and every repair the mission dispatches runs as its actor with the
        consents that actor actually holds.

        With ``template``, the body is compiled by MissionForge into exactly the fields
        this route already validates, and the compiled result goes through the same
        validator — a template cannot reach a field or a policy a direct request could
        not. Without it, the body is validated directly. ``recovery`` may *lower* what a
        template offers and never raise it.
        """
        _continuum_local(request)
        refusal = _mission_request_refusal(payload)
        if refusal:
            raise HTTPException(status_code=403, detail=refusal)
        store = getattr(app.state, "mission_store", None)
        if store is None:
            raise HTTPException(status_code=503, detail="the mission store is unavailable")
        from actionmesh.voiceos.continuum_mission import Lifecycle, Mission, transition

        fields = dict(payload)
        template_id = payload.get("template")
        if template_id is not None:
            from actionmesh.voiceos.missionforge import (
                TemplateError,
                compile_template,
                lower_recovery,
            )
            from actionmesh.voiceos.missionforge import (
                template as lookup_template,
            )

            if not isinstance(template_id, str) or not template_id.strip():
                raise HTTPException(status_code=422, detail="template must name a template")
            chosen = lookup_template(template_id.strip())
            if chosen is None:
                raise HTTPException(status_code=404, detail="no such mission template")
            parameters = payload.get("parameters") or {}
            try:
                compiled = compile_template(chosen, parameters)
                requested = payload.get("recovery")
                if requested is not None:
                    compiled["recovery"] = lower_recovery(
                        compiled["recovery"], str(requested)
                    )
            except TemplateError as exc:
                raise HTTPException(status_code=422, detail=str(exc)) from exc
            # Anything the caller sent beyond identity and the template inputs is ignored
            # rather than merged: a template's fields are the template's, and letting a
            # body override its resource or conditions would make the typed contract a
            # suggestion.
            fields = {
                **compiled,
                "mission_id": payload.get("mission_id"),
                "actor_id": payload.get("actor_id"),
                "project_id": payload.get("project_id"),
                "device_id": payload.get("device_id"),
                "cooldown_s": payload.get("cooldown_s", 0),
                "expires_at": payload.get("expires_at"),
            }
        built = _mission_fields(fields, device_id=_voiceos_local_device_id,
                                project_exists=_mission_project_exists())
        mission = Mission(
            mission_id=str(payload.get("mission_id") or f"mission_{uuid.uuid4().hex[:10]}"),
            state=Lifecycle.READY,
            **built,
        )
        transition(mission, Lifecycle.ACTIVE, reason="a person created the mission",
                   now=time.time())
        # Observed immediately rather than after one whole interval, so a client that
        # created a mission sees it move instead of an idle row.
        store.save_mission(mission, next_observation_at=time.time())
        out = mission.as_dict()
        if template_id is not None:
            out["template"] = fields.get("template", "")
            out["template_version"] = fields.get("template_version", 0)
        return out

    @app.get("/voiceos/mission-templates")
    def mission_templates(request: Request) -> dict[str, Any]:
        """The typed templates this build ships, with the parameters each takes."""
        _continuum_local(request)
        from actionmesh.voiceos.missionforge import describe, templates

        return {"templates": [describe(item) for item in templates()]}

    @app.get("/voiceos/missions")
    def missions_list(request: Request, limit: int = 50) -> dict[str, Any]:
        """Persistent missions, newest first. Local operator only, like the rest."""
        _continuum_local(request)
        store = getattr(app.state, "mission_store", None)
        if store is None:
            raise HTTPException(status_code=503, detail="the mission store is unavailable")
        if not 1 <= limit <= 200:
            raise HTTPException(status_code=422, detail="limit must be 1..200")
        return {"missions": [mission.as_dict() for mission in store.list_missions(limit=limit)]}

    @app.get("/voiceos/missions/{mission_id}")
    def missions_get(request: Request, mission_id: str) -> dict[str, Any]:
        """One mission, its attempts and its pending actions.

        The attempts are what makes a mission auditable after the fact: each names what
        was proposed, what was approved, what ran and what the independent observation
        said afterwards.
        """
        _continuum_local(request)
        store = getattr(app.state, "mission_store", None)
        if store is None:
            raise HTTPException(status_code=503, detail="the mission store is unavailable")
        loaded = store.get_mission(mission_id)
        if loaded is None:
            raise HTTPException(status_code=404, detail="mission not found")
        mission, due = loaded
        attempts = store.attempts_for(mission_id)
        # `repairs` counts reservations spent (a proposal is budget, spent at reservation
        # time), which is NOT the same as effects dispatched. Report the two separately so
        # a reader is never told one when the other happened: a parked proposal a person
        # rejected consumed budget but produced no effect.
        dispatched_states = {"dispatching", "dispatched", "verifying", "recovered", "failed"}
        dispatches = sum(1 for a in attempts if str(a.get("state") or "") in dispatched_states)
        mission_view = mission.as_dict()
        mission_view["dispatches"] = dispatches
        return {
            "mission": mission_view,
            "next_observation_at": due,
            "attempts": attempts,
            "pending_actions": store.pending_actions_for(mission_id),
        }

    @app.post("/voiceos/missions/{mission_id}/cancel")
    async def missions_cancel(request: Request, mission_id: str) -> dict[str, Any]:
        """Stop a mission and make the stop real.

        Cancelling is not a label. Every parked action the mission proposed is closed so
        no approval can resume it afterwards, and any execution still in flight for one
        of them is asked to stop. The order matters: the actions are closed *before* the
        executions are cancelled, so a resume racing this request finds a closed binding
        rather than an execution it can still start.
        """
        _continuum_local(request)
        store = getattr(app.state, "mission_store", None)
        if store is None:
            raise HTTPException(status_code=503, detail="the mission store is unavailable")
        loaded = store.get_mission(mission_id)
        if loaded is None:
            raise HTTPException(status_code=404, detail="mission not found")
        mission, _due = loaded
        if mission.state.terminal:
            return {
                "mission": mission.as_dict(),
                "cancelled": False,
                "reason": f"the mission is already {mission.state.value}",
            }
        pending_actions = store.pending_actions_for(mission_id)
        closed = [
            action_id for action_id in pending_actions
            if store.cancel_action(action_id, now=time.time())
        ]
        cancelled_executions: list[str] = []
        for attempt in store.attempts_for(mission_id, limit=50):
            execution_id = str(attempt.get("execution_id") or "")
            if not execution_id or attempt.get("state") in {
                "recovered", "failed", "unknown", "interrupted", "escalated", "cancelled",
            }:
                continue
            answer = engine.request_cancel(execution_id)
            if answer.get("recorded") or answer.get("already_requested"):
                cancelled_executions.append(execution_id)
        from actionmesh.voiceos.continuum_mission import Lifecycle, TransitionError, transition

        try:
            transition(
                mission, Lifecycle.CANCELLED,
                reason="a person cancelled the mission", now=time.time(),
            )
        except TransitionError as exc:
            raise HTTPException(status_code=409, detail=str(exc)) from exc
        store.save_mission(mission, next_observation_at=None)
        return {
            "mission": mission.as_dict(),
            "cancelled": True,
            "closed_actions": closed,
            "cancelled_executions": cancelled_executions,
        }

    @app.post("/voiceos/missions/{mission_id}/pause")
    async def missions_pause(request: Request, mission_id: str) -> dict[str, Any]:
        """Stop dispatching for a mission, leaving it resumable."""
        _continuum_local(request)
        store = getattr(app.state, "mission_store", None)
        if store is None:
            raise HTTPException(status_code=503, detail="the mission store is unavailable")
        loaded = store.get_mission(mission_id)
        if loaded is None:
            raise HTTPException(status_code=404, detail="mission not found")
        return _mission_move(store, loaded[0], "pause", request)

    @app.post("/voiceos/missions/{mission_id}/resume")
    async def missions_resume_route(request: Request, mission_id: str) -> dict[str, Any]:
        """Let a paused mission act again, without reviving a terminal one."""
        _continuum_local(request)
        store = getattr(app.state, "mission_store", None)
        if store is None:
            raise HTTPException(status_code=503, detail="the mission store is unavailable")
        loaded = store.get_mission(mission_id)
        if loaded is None:
            raise HTTPException(status_code=404, detail="mission not found")
        return _mission_move(store, loaded[0], "resume", request)

    @app.get("/voiceos/missions/{mission_id}/incidents")
    def missions_incidents(request: Request, mission_id: str) -> dict[str, Any]:
        """The incidents a mission has opened, newest first.

        A violation opens one incident and continues it until the goal holds again, so
        this is the mission's account of what broke — not a log line per cycle. Each
        incident carries the hypotheses CausalXRay could build from what was actually
        observed, and a conclusion of ``unknown_cause`` when no observation established
        one.
        """
        _continuum_local(request)
        store = getattr(app.state, "mission_store", None)
        if store is None:
            raise HTTPException(status_code=503, detail="the mission store is unavailable")
        if store.get_mission(mission_id) is None:
            raise HTTPException(status_code=404, detail="mission not found")
        return {"mission_id": mission_id, "incidents": store.incidents_for(mission_id)}

    @app.get("/voiceos/missions/{mission_id}/receipts")
    def missions_receipts(request: Request, mission_id: str) -> dict[str, Any]:
        """Recovery receipts for a mission's settled attempts.

        Each receipt binds the proposal, the approval that named it, the attempt, the
        execution and the independent observations that bracket it. An attempt whose
        outcome cannot be attributed — no after-observation, no proposal digest — is
        reported in ``unavailable`` with the reason rather than issued hollow.
        """
        _continuum_local(request)
        store = getattr(app.state, "mission_store", None)
        if store is None:
            raise HTTPException(status_code=503, detail="the mission store is unavailable")
        loaded = store.get_mission(mission_id)
        if loaded is None:
            raise HTTPException(status_code=404, detail="mission not found")
        mission, _due = loaded
        from actionmesh.core.audit.recovery_receipt import MissingRecord, build

        receipts: list[dict[str, Any]] = []
        unavailable: list[dict[str, str]] = []
        for attempt in store.attempts_for(mission_id, limit=50):
            approval = None
            action_id = str(attempt.get("action_id") or "")
            if action_id and hasattr(store, "action_binding"):
                with contextlib.suppress(Exception):
                    approval = store.action_binding(action_id)
            execution = (
                engine.record(str(attempt.get("execution_id")))
                if attempt.get("execution_id") else None
            )
            try:
                receipt = build(mission=mission, attempt=attempt, execution=execution,
                                approval=approval)
            except MissingRecord as exc:
                unavailable.append({
                    "attempt_id": str(attempt.get("attempt_id") or ""),
                    "reason": str(exc),
                })
                continue
            receipts.append(receipt.as_dict())
        return {
            "mission_id": mission_id,
            "receipts": receipts,
            "unavailable": unavailable,
        }

    # -- G12 Vantage interoperability: a versioned, authenticated bridge ---
    #
    # This is a DESCRIPTOR surface, not a second engine. The core operations a
    # Vantage client drives (propose/execute/approve/status/cancel) are the ordinary
    # routes above, so there is exactly one execution pipeline and one approval path.
    # These three routes only *read* existing state: the contract the client
    # negotiates against, and thin projections over the incidents and receipts the
    # mission store already holds. They add no grants: ``_context`` still refuses a
    # body that names ``grants`` or ``policy`` on the way to ``/execute``.
    #
    # Authorization: the bearer middleware has already run, so a revoked/expired
    # credential never reaches here. ``_bridge_caller`` additionally refuses a
    # credentialed caller that is not on loopback unless the request arrived over
    # https -- a transport rule this bridge enforces on top of the bearer check -- and
    # scopes every read to the caller's own actor, exactly as ``/executions`` and the
    # missions routes do.

    def _bridge_caller(request: Request) -> tuple[str, bool]:
        """The actor this bridge request acts as, or a uniform 401/403.

        Returns ``(actor, local)``. ``actor`` is the paired credential's actor, or
        ``"voiceos-local"`` for the machine's own operator. A credentialed caller that
        is not on loopback must have arrived over https; the bridge never widens a
        bearer token's reach over a plaintext remote connection.
        """
        credential = getattr(request.state, "credential", None)
        if credential is not None:
            if not _is_local(request) and request.url.scheme != "https":
                raise HTTPException(
                    status_code=403,
                    detail="a paired credential may only use the bridge over https "
                    "or from the machine itself",
                )
            return str(credential.actor_id), False
        if _is_local(request):
            return "voiceos-local", True
        # A remote caller with no credential has no actor; refuse rather than invent one.
        raise HTTPException(status_code=401, detail="a paired credential is required")

    def _bridge_version(request: Request) -> int:
        """Negotiate the bridge contract version, or answer 409 on a mismatch."""
        raw = request.query_params.get("contract_version")
        try:
            return vantage_bridge.check_contract_version(raw)
        except vantage_bridge.UnsupportedContractVersion as exc:
            raise HTTPException(status_code=409, detail=str(exc)) from exc

    def _bridge_mission() -> Any:
        store = getattr(app.state, "mission_store", None)
        if store is None:
            raise HTTPException(status_code=503, detail="the mission store is unavailable")
        return store

    # -- Vantage wire-contract compatibility (real Vantage client) ---------
    #
    # The G12 /bridge/v1 routes are a descriptor. The actual Vantage client speaks its
    # own envelope on /vantage/v1/discover and /vantage/v1/execute, so these two routes
    # translate that envelope onto the one pipeline: registry -> policy -> approval ->
    # executor -> verification -> audit. No second engine, no client-supplied authority.
    def _vantage_envelope_guard(request: Request) -> None:
        version = request.headers.get(vantage_compat.CONTRACT_HEADER, "")
        # A client that names a version we cannot speak is refused (it will report a
        # version mismatch), rather than handed a shape it may misread. Absent counts as
        # the version this build serves.
        if version and not vantage_compat.contract_compatible(version):
            raise HTTPException(
                status_code=409,
                detail=f"this bridge speaks interop contract "
                       f"{vantage_compat.VANTAGE_CONTRACT_VERSION}, not {version}",
            )

    @app.get("/vantage/v1/discover")
    def vantage_discover(request: Request) -> dict[str, Any]:
        """Discovery in Vantage's envelope: who we are and what the registry can do.

        Read-only and authorizes nothing. The capability list is exactly the actions the
        registry actually implements (the same set ``/capabilities`` reports), so a client
        never sees a capability it cannot invoke.
        """
        _vantage_envelope_guard(request)
        # Require the same identity the bridge requires; an uncredentialed remote caller
        # is refused (Vantage treats a 4xx as REJECTED, which is the honest answer).
        _bridge_caller(request)
        caps = [cap.action for cap in engine.registry.discover()]
        return vantage_compat.envelope(
            ok=True, capability="discover",
            result=vantage_compat.discover_result(caps),
        )

    @app.post("/vantage/v1/execute")
    async def vantage_execute(request: Request, payload: dict[str, Any]) -> dict[str, Any]:
        """One consequential execution in Vantage's envelope, through the real pipeline.

        The body names an action and its parameters — never a graph, never grants. The
        graph is built here from the *registered* definition, so risk and permissions are
        the registry's, not the caller's. The deployment's standing policy is applied by
        ``_context``; a risk-gated action parks and returns ``ok:false`` with the pending
        execution id, which the client can approve out-of-band via ``/approvals``.
        """
        _vantage_envelope_guard(request)
        credential = getattr(request.state, "credential", None)
        _throttle("execute",
                  credential.actor_id if credential is not None else _peer(request))
        try:
            action_type, confirmation_id, params = vantage_compat.parse_execute_request(payload)
            if not engine.registry.has(action_type):
                raise ValueError(f"this deployment does not implement {action_type!r}")
            graph = _validated_graph(
                vantage_compat.graph_for_action(action_type, params)
            )
            context = _context(
                {"intent": f"vantage:{confirmation_id}"},
                app.state.consent_store,
                credential=getattr(request.state, "credential", None),
                credentials=app.state.credentials,
                policy=app.state.standing_policy,
            )
            result = await engine.execute(graph, context)
        except (GraphError, TypeError, ValueError, KeyError) as exc:
            return vantage_compat.envelope(
                ok=False, capability="execute", error=str(exc),
            )
        record = result.to_dict()
        state = str(record.get("state") or "")
        # Awaiting approval is not success: return ok:false with the execution id so the
        # client knows a human step remains. Vantage only reads a receipt when ok:true.
        if state in {"waiting_approval", "waiting_permission", "pending"}:
            return vantage_compat.envelope(
                ok=False, capability="execute",
                result={"execution_id": record.get("execution_id", ""), "state": state},
                error="a person must approve this action before it runs",
            )
        receipt_id = str(record.get("receipt_id") or record.get("execution_id") or "")
        return vantage_compat.envelope(
            ok=True, capability="execute",
            result={
                "receipt_id": receipt_id,
                "state": state,
                # A bounded, content-free summary; the full record is read via /executions.
                "output": {
                    "execution_id": record.get("execution_id", ""),
                    "nodes": {name: {"state": node.get("state", ""),
                                     "verified": node.get("verified")}
                              for name, node in (record.get("nodes") or {}).items()},
                },
            },
        )

    @app.get("/bridge/v1/contract")
    def bridge_contract(request: Request) -> dict[str, Any]:
        """The versioned contract a Vantage client negotiates against.

        Reports the bridge contract version, the wire protocol and API contract in
        force, the registry's implemented capabilities, and — crucially — *where* the
        ordinary propose/execute/approve/cancel routes are. It authorizes nothing.
        """
        _bridge_caller(request)
        _bridge_version(request)
        return vantage_bridge.contract_descriptor(
            engine.registry, api_contract=_API_CONTRACT
        )

    @app.get("/bridge/v1/incidents/{incident_id}")
    def bridge_incident(request: Request, incident_id: str) -> dict[str, Any]:
        """One incident, projected from the mission store, scoped to the caller.

        The incident record is read through the store's own accessors (never a raw
        query); a caller may only read an incident on a mission its own actor owns. A
        missing incident and another actor's incident answer identically, so the
        bridge does not become an oracle for which incident ids are real.
        """
        actor, local = _bridge_caller(request)
        _bridge_version(request)
        store = _bridge_mission()
        found = vantage_bridge.find_incident(store, incident_id)
        if found is None:
            raise HTTPException(status_code=404, detail="incident not found")
        mission_id, incident = found
        if not local:
            loaded = store.get_mission(mission_id)
            owner = str(getattr(loaded[0], "actor_id", "") or "") if loaded else ""
            if owner != actor:
                raise HTTPException(status_code=404, detail="incident not found")
        return {
            "contract_version": vantage_bridge.BRIDGE_CONTRACT_VERSION,
            "mission_id": mission_id,
            "incident": vantage_bridge.incident_view(incident),
        }

    @app.get("/bridge/v1/missions/{mission_id}/evidence")
    def bridge_mission_evidence(request: Request, mission_id: str) -> dict[str, Any]:
        """A mission's incidents and recovery receipts as one evidence bundle.

        Mirrors the existing incidents and receipts routes, scoped to the caller's
        actor. An attempt whose outcome cannot be attributed is reported in
        ``unavailable``, never issued as a hollow receipt, and the bundle never claims
        the executor verified its own work.
        """
        actor, local = _bridge_caller(request)
        _bridge_version(request)
        store = _bridge_mission()
        loaded = store.get_mission(mission_id)
        if loaded is None:
            raise HTTPException(status_code=404, detail="mission not found")
        if not local and str(getattr(loaded[0], "actor_id", "") or "") != actor:
            raise HTTPException(status_code=404, detail="mission not found")
        bundle = vantage_bridge.evidence_bundle(store, engine, mission_id)
        if bundle is None:  # pragma: no cover - store said it existed a moment ago
            raise HTTPException(status_code=404, detail="mission not found")
        return bundle

    # -- SkillForge: governed reusable workflows (G10) ---------------------
    #
    # A skill *describes* a workflow graph in the existing ActionGraph shape and is
    # run through the *same* ``_validated_graph`` + ``engine.execute`` path every
    # other action uses. These routes store and switch a description; they never
    # authorize, approve or dispatch. A skill carries no authority: a body with
    # ``grants``/``permissions``/``policy`` is refused, the declared risk can never
    # lower the pipeline's ``max(action, definition)``, and execution still needs the
    # actor's real consents (and approval) exactly as a bare ``/execute`` would.

    def _skill_store() -> SkillStore:
        store = getattr(app.state, "skill_store", None)
        if store is None:
            raise HTTPException(status_code=503, detail="the skill store is unavailable")
        return store

    def _skill_manifest(skill: Skill) -> dict[str, Any]:
        """A skill as a manifest, paired with the risk the graph *actually* carries.

        ``declared_risk`` is what the author claimed; ``effective_risk`` is the
        highest ``max(action, definition)`` over the graph, computed from the
        registry, so a skill that claims "low" over a critical action reads honestly.
        """
        effective = RiskLevel.LOW
        with contextlib.suppress(Exception):
            graph = skill.forge_graph()
            for node in graph.nodes:
                for action in (node.action, node.compensation):
                    if action is None:
                        continue
                    try:
                        resolved = engine.registry.resolve(action)
                    except Exception:
                        continue
                    effective = max_risk(effective, resolved.effective_risk)
        manifest = skill.as_dict()
        manifest["effective_risk"] = effective.value
        manifest["declared_risk_can_lower"] = False
        return manifest

    @app.post("/voiceos/skills")
    def skills_create(request: Request, payload: dict[str, Any]) -> dict[str, Any]:
        """Validate and store a skill. It is inert (``stored``) until activated.

        Every action type in the graph must be a registered capability, the graph must
        be structurally sound, and any field that would let the skill define its own
        authority is refused. Validation happens *before* storage, so an imported or
        generated skill that names an invented capability is never written.
        """
        _continuum_local(request)
        store = _skill_store()
        try:
            skill = validate_skill_request(payload, engine.registry)
        except SkillError as exc:
            raise HTTPException(status_code=422, detail=str(exc)) from exc
        store.save_new_version(skill)
        app.state.audit.append(
            kind="skill",
            actor=_actor_for(request),
            subject=skill.skill_id,
            decision="created",
            result=f"v{skill.version} stored (inert)",
            payload={"version": skill.version, "source": skill.source},
        )
        return {"skill": _skill_manifest(skill)}

    @app.get("/voiceos/skills")
    def skills_list(request: Request, limit: int = 100) -> dict[str, Any]:
        """Each skill's newest version. Local operator only, like the rest."""
        _continuum_local(request)
        if not 1 <= limit <= 200:
            raise HTTPException(status_code=422, detail="limit must be 1..200")
        return {"skills": [_skill_manifest(skill) for skill in _skill_store().list(limit=limit)]}

    @app.get("/voiceos/skills/{skill_id}")
    def skills_get(request: Request, skill_id: str, version: int | None = None) -> dict[str, Any]:
        """One skill version (default: newest) as a manifest."""
        _continuum_local(request)
        skill = _skill_store().get(skill_id, version)
        if skill is None:
            raise HTTPException(status_code=404, detail="skill not found")
        return {"skill": _skill_manifest(skill)}

    @app.post("/voiceos/skills/{skill_id}/activate")
    def skills_activate(
        request: Request, skill_id: str, payload: dict[str, Any] | None = None
    ) -> dict[str, Any]:
        """Activate one version. An old activation does not carry to a newer one."""
        _continuum_local(request)
        body = payload or {}
        store = _skill_store()
        version = body.get("version")
        target = int(version) if isinstance(version, int) else store.latest_version(skill_id)
        if target == 0:
            raise HTTPException(status_code=404, detail="skill not found")
        try:
            skill = store.activate(skill_id, target, now=time.time())
        except SkillError as exc:
            raise HTTPException(status_code=409, detail=str(exc)) from exc
        if skill is None:
            raise HTTPException(status_code=404, detail="skill version not found")
        app.state.audit.append(
            kind="skill",
            actor=_actor_for(request),
            subject=skill_id,
            decision="activated",
            result=f"v{skill.version} active",
            payload={"version": skill.version},
        )
        return {"skill": _skill_manifest(skill)}

    @app.post("/voiceos/skills/{skill_id}/disable")
    def skills_disable(request: Request, skill_id: str) -> dict[str, Any]:
        """Disable the newest version: it stops being runnable, reversibly."""
        _continuum_local(request)
        store = _skill_store()
        if store.get(skill_id) is None:
            raise HTTPException(status_code=404, detail="skill not found")
        skill = store.disable(skill_id, now=time.time())
        return {"skill": _skill_manifest(skill) if skill is not None else None}

    @app.post("/voiceos/skills/{skill_id}/revoke")
    def skills_revoke(request: Request, skill_id: str) -> dict[str, Any]:
        """Revoke every version, terminally. A revoked skill can never run again."""
        _continuum_local(request)
        store = _skill_store()
        changed = store.revoke(skill_id, now=time.time())
        if changed == 0:
            raise HTTPException(status_code=404, detail="skill not found")
        app.state.audit.append(
            kind="skill",
            actor=_actor_for(request),
            subject=skill_id,
            decision="revoked",
            result="terminal",
            payload={"versions": changed},
        )
        return {"skill_id": skill_id, "revoked_versions": changed}

    @app.post("/voiceos/skills/{skill_id}/versions")
    def skills_bump(request: Request, skill_id: str, payload: dict[str, Any]) -> dict[str, Any]:
        """Store a new version, validated as a create is. The new version is inert.

        A version bump supersedes the old one: the new row is ``stored`` (not active)
        and gets its own ``activated_version``, so any approval or activation given for
        the old version cannot authorize this one's changed behaviour.
        """
        _continuum_local(request)
        store = _skill_store()
        base = store.latest_version(skill_id)
        if base == 0:
            raise HTTPException(status_code=404, detail="skill not found")
        fields = {**payload, "skill_id": skill_id}
        try:
            skill = validate_skill_request(fields, engine.registry, base_version=base + 1)
        except SkillError as exc:
            raise HTTPException(status_code=422, detail=str(exc)) from exc
        store.save_new_version(skill)
        app.state.audit.append(
            kind="skill",
            actor=_actor_for(request),
            subject=skill_id,
            decision="versioned",
            result=f"v{skill.version} stored (inert)",
            payload={"version": skill.version},
        )
        return {"skill": _skill_manifest(skill)}

    @app.post("/voiceos/skills/{skill_id}/execute")
    async def skills_execute(
        request: Request, skill_id: str, payload: dict[str, Any] | None = None
    ) -> dict[str, Any]:
        """Run an active skill's workflow through the one execution pipeline.

        The stored graph is rebuilt and handed to ``_validated_graph`` + ``engine.execute``
        with the *caller's own* context and the deployment's standing policy — the exact
        path ``/execute`` uses. This route adds no authority: eligibility (active,
        current version) is the only thing it checks beyond what ``/execute`` checks,
        and a CRITICAL action still parks for approval exactly as it would directly.
        """
        _continuum_local(request)
        body = payload or {}
        store = _skill_store()
        version = body.get("version")
        target = int(version) if isinstance(version, int) else None
        try:
            skill = store.runnable(skill_id, version=target)
        except SkillError as exc:
            raise HTTPException(status_code=409, detail=str(exc)) from exc
        try:
            graph = skill.forge_graph()
            graph.intent = graph.intent or f"skill {skill.name} v{skill.version}"
            graph = _validated_graph(graph.model_dump())
        except (SkillError, GraphError, TypeError, ValueError, KeyError) as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc
        # Build the *caller's own* context exactly as `/execute` does, defaulting to
        # the local operator when no credential names the actor. The pipeline then
        # judges the actor named here against the deployment's standing policy; a
        # skill cannot name a different actor than the credential it was called with.
        context_payload: dict[str, Any] = {}
        if getattr(request.state, "credential", None) is None:
            context_payload["actor"] = body.get("actor") or {"id": _actor_for(request)}
        elif body.get("actor") is not None:
            context_payload["actor"] = body["actor"]
        try:
            context = _context(
                context_payload,
                app.state.consent_store,
                credential=getattr(request.state, "credential", None),
                credentials=app.state.credentials,
                policy=app.state.standing_policy,
            )
        except (TypeError, ValueError, KeyError) as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc
        result = await engine.execute(graph, context)
        out = result.to_dict()
        out["skill_id"] = skill.skill_id
        out["skill_version"] = skill.version
        return out

    # -- MCP: locally-registered stdio servers (G09 product wiring) ----------
    # These routes configure *which* stdio MCP server this laptop launches and *which*
    # of its discovered tools an operator has approved. They never run a tool: an
    # approved tool becomes an ordinary ``ActionDefinition`` and is dispatched through
    # ``/execute`` (registry -> PolicyEngine -> consents -> approval -> executor ->
    # McpProvider). A discovered tool with no approval is never registered, so it stays
    # an unknown action the registry rejects. The server never supplies the risk or the
    # permissions — the operator does, from the concrete catalog.

    def _mcp_manager() -> McpManager:
        manager = getattr(app.state, "mcp_manager", None)
        if manager is None:
            reason = getattr(app.state, "mcp_store_error", "") or (
                "no laptop agent is configured, so there is no command boundary to launch "
                "an MCP server against"
            )
            raise HTTPException(status_code=503, detail=f"MCP is unavailable: {reason}")
        return manager

    @app.post("/voiceos/mcp/servers")
    async def mcp_register_server(request: Request, payload: dict[str, Any]) -> dict[str, Any]:
        """Register (and validate) a stdio MCP server launch command. Local only.

        The command is checked against this laptop's command boundary exactly as a
        terminal action is: an allowlisted executable, an argv list (never a shell
        string), inside a permitted directory. A refused command is reported, nothing is
        stored, and the server is created *disabled* — enabling is a separate press.
        """
        _continuum_local(request)
        manager = _mcp_manager()
        command = payload.get("command")
        arguments = payload.get("arguments", [])
        working_directory = payload.get("working_directory", "")
        if not isinstance(command, str) or not command.strip():
            raise HTTPException(status_code=400, detail="command is required")
        if not isinstance(arguments, list) or not all(isinstance(a, str) for a in arguments):
            raise HTTPException(status_code=400, detail="arguments must be a list of strings")
        if not isinstance(working_directory, str):
            raise HTTPException(status_code=400, detail="working_directory must be a string")
        try:
            config = manager.register_server(
                command=command,
                arguments=arguments,
                working_directory=working_directory,
                server_id=str(payload.get("server_id", "")),
                now=time.time(),
            )
        except McpConfigError as exc:
            raise HTTPException(status_code=422, detail=str(exc)) from exc
        app.state.audit.append(
            kind="mcp",
            actor=_actor_for(request),
            subject=config.server_id,
            decision="registered",
            result="disabled",
            payload={"command": config.command, "arguments": list(config.arguments)},
        )
        return {"server": config.as_dict()}

    @app.get("/voiceos/mcp/servers")
    def mcp_list_servers(request: Request) -> dict[str, Any]:
        """Every registered server with its live health. Local operator only."""
        _continuum_local(request)
        manager = _mcp_manager()
        servers = []
        for config in manager.list_servers():
            try:
                servers.append(manager.health(config.server_id))
            except McpStoreError:
                servers.append(config.as_dict())
        return {"servers": servers}

    @app.get("/voiceos/mcp/servers/{server_id}/tools")
    async def mcp_discover_tools(request: Request, server_id: str) -> dict[str, Any]:
        """Discover a server's tools. Descriptions only — discovery authorizes nothing."""
        _continuum_local(request)
        manager = _mcp_manager()
        try:
            tools = await manager.discover(server_id)
        except McpStoreError as exc:
            raise HTTPException(status_code=404, detail=str(exc)) from exc
        except Exception as exc:
            raise HTTPException(
                status_code=502, detail=f"MCP server could not be reached: {exc}"
            ) from exc
        return {"server_id": server_id, "tools": manager.tools_view(server_id, tools)}

    @app.post("/voiceos/mcp/servers/{server_id}/enable")
    async def mcp_enable_server(request: Request, server_id: str) -> dict[str, Any]:
        """Launch and register an enabled server. Local only."""
        _continuum_local(request)
        manager = _mcp_manager()
        try:
            config = await manager.enable(server_id, now=time.time())
        except McpStoreError as exc:
            raise HTTPException(status_code=404, detail=str(exc)) from exc
        except Exception as exc:
            raise HTTPException(
                status_code=502, detail=f"MCP server could not be started: {exc}"
            ) from exc
        app.state.audit.append(
            kind="mcp",
            actor=_actor_for(request),
            subject=server_id,
            decision="enabled",
            result="connected",
            payload={},
        )
        return {"server": manager.health(config.server_id)}

    @app.post("/voiceos/mcp/servers/{server_id}/disable")
    async def mcp_disable_server(request: Request, server_id: str) -> dict[str, Any]:
        """Stop a server and drop its provider. Later calls to it are refused. Local only."""
        _continuum_local(request)
        manager = _mcp_manager()
        config = await manager.disable(server_id, now=time.time())
        if config is None:
            raise HTTPException(status_code=404, detail="mcp server not found")
        app.state.audit.append(
            kind="mcp",
            actor=_actor_for(request),
            subject=server_id,
            decision="disabled",
            result="stopped",
            payload={},
        )
        return {"server": config.as_dict()}

    @app.post("/voiceos/mcp/servers/{server_id}/tools/{tool_name}/approve")
    async def mcp_approve_tool(
        request: Request, server_id: str, tool_name: str, payload: dict[str, Any]
    ) -> dict[str, Any]:
        """Register one discovered tool as an action, with the operator's own contract.

        ``action_name``, ``risk`` and ``permissions`` come from the *operator*, never the
        server. The permissions must be concrete catalog scopes, so a tool cannot require
        a consent the product does not already understand, and the risk is authoritative
        in ``max(action, definition)`` so an operator cannot make a CRITICAL action run
        without approval. Approval authorizes nothing: it only makes the tool a
        dispatchable action the existing pipeline still has to allow.
        """
        _continuum_local(request)
        manager = _mcp_manager()
        action_name = payload.get("action_name")
        risk_raw = payload.get("risk", "medium")
        permissions = payload.get("permissions")
        description = payload.get("description", "")
        if not isinstance(action_name, str) or not action_name.strip():
            raise HTTPException(status_code=400, detail="action_name is required")
        if not isinstance(permissions, list) or not permissions:
            raise HTTPException(
                status_code=400, detail="permissions must be a non-empty list"
            )
        if not isinstance(description, str):
            raise HTTPException(status_code=400, detail="description must be a string")
        try:
            risk = _enum(RiskLevel, risk_raw, "risk")
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc
        try:
            result = await manager.approve_tool(
                server_id,
                tool_name,
                action_name=action_name,
                risk=risk,
                permissions=permissions,
                description=description,
                now=time.time(),
            )
        except McpStoreError as exc:
            raise HTTPException(status_code=404, detail=str(exc)) from exc
        except McpConfigError as exc:
            raise HTTPException(status_code=422, detail=str(exc)) from exc
        app.state.audit.append(
            kind="mcp",
            actor=_actor_for(request),
            subject=f"{server_id}:{tool_name}",
            decision="approved",
            result=result["action_name"],
            payload={"risk": result["risk"], "permissions": result["permissions"]},
        )
        return {"approval": result}

    @app.get("/voiceos/runtime")
    def voiceos_runtime(request: Request) -> dict[str, Any]:
        """What the persistent-mission runtime is actually doing, right now.

        Four separate readiness facts, because they fail independently: the HTTP
        service can answer while the store is unopenable, the store can open while no
        observer capability is registered, and both can work with no model configured.
        Collapsing them into one "ready" flag would hide the failure a person is looking
        at. Nothing here is a metric this process did not measure.
        """
        store = getattr(app.state, "mission_store", None)
        coordinator = getattr(app.state, "mission_coordinator", None)
        observer = getattr(app.state, "mission_observer", None)
        registry = engine.registry
        observations = [
            name for name in ("device.app.status_native", "device.server.status",
                              "device.files.info", "device.files.hash")
            if registry.has(name)
        ]
        due = 0
        active = 0
        pending = 0
        if store is not None:
            try:
                active = len(store.list_missions(limit=200, include_terminal=False))
                due = len(store.due_missions(now=time.time(), limit=200))
                pending = sum(
                    1 for mission in store.list_missions(limit=200, include_terminal=False)
                    if mission.state.value == "waiting_approval"
                )
            except Exception:
                # A store that cannot answer is reported as unknown, not as zero.
                active = due = pending = -1
        return {
            "backend": "ready",
            "storage": {
                "ready": store is not None,
                "error": getattr(app.state, "mission_store_error", ""),
                "schema": store.schema_version() if store is not None else None,
            },
            "observation": {
                # Observing needs a store to schedule against and a capability to run.
                "ready": store is not None and observer is not None and bool(observations),
                "capabilities": observations,
            },
            "recovery": {
                # Recovery needs dispatch adapters and at least one repair capability.
                "ready": getattr(app.state, "mission_recovery", None) is not None,
                "dispatches": getattr(app.state, "mission_recovery", None) is not None,
                # Why the last dependency check could not answer. A gate that silently
                # fails open is indistinguishable from one with nothing to report.
                "dependency_error": str(
                    getattr(app.state, "mission_dependency_error", "") or ""),
                "dependency_last": getattr(app.state, "mission_dependency_last", None),
                # Resources currently held by a consequential operation. A person looking
                # at "why is my repair waiting" needs the answer, not a guess.
                "resources_in_use": _held_resources(store),
            },
            "model_assistance": {
                # Deliberately separate: the deterministic runtime never depends on it.
                "available": getattr(app.state, "voiceos_provider", None) is not None,
            },
            "coordinator": {
                "constructed": coordinator is not None,
                "worker": getattr(coordinator, "holder", "") if coordinator else "",
                "last_cycle_at": getattr(app.state, "mission_last_cycle_at", None),
                "last_cycle": getattr(app.state, "mission_last_cycle", None),
                "last_error": getattr(app.state, "mission_coordinator_error", ""),
                "interval_s": getattr(app.state, "mission_interval_s", None),
            },
            "missions": {"active": active, "due": due, "pending_approval": pending},
        }

    @app.post("/voiceos/messages")
    async def voiceos_message(request: Request, payload: dict[str, Any]) -> dict[str, Any]:
        """One conversational turn. It understands and proposes; it never runs."""
        _throttle("voiceos", _credential_key(request))
        text = payload.get("text")
        if not isinstance(text, str) or not text.strip():
            raise HTTPException(status_code=400, detail="text must be a non-empty string")
        actor = _voiceos_actor(request, payload)
        store: VoiceOsStore = _voiceos_store()
        conversation = store.get_conversation(actor)
        conversation.active_session = (
            store.get_session(conversation.active_session_id)
            if conversation.active_session_id
            else None
        )
        # C36: which computer this turn is about -- the conversation's own selection,
        # or the default for a fresh one. The default is the machine this service
        # serves or the single online computer; it is never a guess between several.
        # A selection that no longer resolves keeps its own reason and is *not*
        # replaced by the default: that substitution is the silent re-targeting the
        # work order forbids, and the user can see the reason and pick again.
        target = _voiceos_selected_target(conversation)
        reasoner = app.state.voiceos_reasoner(target.device_id)
        # C37: `understand` calls the planner, which may make one blocking HTTPS call
        # to a model. On this event loop that would stall every other request in the
        # process for up to the configured timeout, so the whole turn runs in a worker
        # thread. `plan` refuses to dial on a loop thread and falls back with a note,
        # which means this offload is the difference between a working model and a
        # stated non-answer rather than a silent stall.
        understanding = await asyncio.to_thread(reasoner.understand, text, conversation)
        reply = understanding.reply
        if understanding.kind == "clear":
            store.clear_conversation(actor)
            # Clearing forgets the conversation, not the computer the user selected:
            # a control surface that silently re-aimed itself would be a target change
            # nobody asked for.
            kept = conversation.device_id if target.resolved else ""
            conversation = Conversation(actor_id=actor, device_id=kept)
        else:
            conversation.remember("user", text)
            conversation.remember("voiceos", reply)
        if understanding.kind == "device" and understanding.target is not None:
            # A switch is the one turn whose *own* result is the new selection, so the
            # response reports it rather than what the turn was addressed to. The
            # reasoner already resolved and validated this id; writing it here makes it
            # the conversation's -- not a grant, just where future work is addressed.
            _voiceos_remember_target(conversation, understanding.target.device_id)
            target = understanding.target
        session_id = understanding.session.session_id if understanding.session else ""
        if understanding.session is not None:
            store.save_session(understanding.session)
            conversation.active_session_id = understanding.session.session_id
            conversation.active_session = understanding.session
        if understanding.kind == "stop" and understanding.target_execution_id:
            engine.request_cancel(understanding.target_execution_id)
        store.save_conversation(conversation)
        notes = list(understanding.notes)
        if app.state.voiceos_llm_note:
            notes.append(str(app.state.voiceos_llm_note))
        notes.extend(app.state.voiceos_template_refusals)
        if understanding.kind == "task" and not target.resolved:
            # Nothing is being aimed at a guessed machine. The plan exists, the run
            # will refuse it, and the sentence says both.
            notes.append(
                target.reason or "no computer is selected; pick one before running this plan"
            )
        return {
            "kind": understanding.kind,
            "reply": reply,
            "session_id": session_id,
            "notes": notes,
            "unresolved": list(understanding.unresolved),
            "target_device": target.device_id,
            "target_name": target.name,
            "target_online": target.online,
            # Always false from this route. Running is a separate press on a session,
            # so a sentence — heard or typed — can never set a machine going.
            "ran": False,
        }

    @app.post("/voiceos/arbitrate")
    def voiceos_arbitrate(request: Request, payload: dict[str, Any]) -> dict[str, Any]:
        """Resolve several specialists' claims about the same question.

        AA-1. A mission may consult more than one role; this route is where their
        proposals are compared. It is deliberately a *pure* comparison: it runs no
        action, authorises nothing and returns no permission — only, for each
        contested statement, whether the roles agreed, disagreed, or were guessing,
        and the distinct evidence behind it.

        A client sends proposals it has already gathered. That is the trust boundary:
        the body is untrusted like any other, so roles and claim counts are bounded,
        and a role this build does not know is refused rather than accepted as a
        free-form string. The output is a resolution list for a reader or for the
        approval gate — never an instruction.
        """
        _throttle("voiceos", _credential_key(request))
        raw = payload.get("proposals")
        if not isinstance(raw, list) or not raw:
            raise HTTPException(status_code=400, detail="proposals must be a non-empty list")
        if len(raw) > ARENA_MAX_PROPOSALS:
            raise HTTPException(
                status_code=400,
                detail=f"proposals must contain at most {ARENA_MAX_PROPOSALS} entries",
            )
        proposals: list[Proposal] = []
        for item in raw:
            if not isinstance(item, dict):
                raise HTTPException(status_code=400, detail="each proposal must be an object")
            role_name = str(item.get("role") or "").strip().lower()
            try:
                role = Role(role_name)
            except ValueError as exc:
                raise HTTPException(
                    status_code=400, detail=f"unknown role {role_name!r}"
                ) from exc
            claims_raw = item.get("claims")
            if not isinstance(claims_raw, list) or len(claims_raw) > ARENA_MAX_CLAIMS:
                raise HTTPException(
                    status_code=400,
                    detail=f"each proposal must have at most {ARENA_MAX_CLAIMS} claims",
                )
            claims: list[Claim] = []
            for claim in claims_raw:
                if not isinstance(claim, dict):
                    raise HTTPException(status_code=400, detail="each claim must be an object")
                statement = claim.get("statement")
                if not isinstance(statement, str) or not statement.strip():
                    raise HTTPException(
                        status_code=400, detail="each claim needs a non-empty statement"
                    )
                evidence = claim.get("evidence") or []
                if not isinstance(evidence, list):
                    raise HTTPException(status_code=400, detail="evidence must be a list")
                claims.append(
                    Claim(
                        role=role,
                        statement=statement.strip()[:ARENA_MAX_STATEMENT_CHARS],
                        evidence=tuple(str(ref)[:200] for ref in evidence[:ARENA_MAX_EVIDENCE]),
                    )
                )
            notes = item.get("notes") or []
            proposals.append(
                Proposal(
                    role=role,
                    claims=tuple(claims),
                    notes=tuple(str(note)[:300] for note in notes[:ARENA_MAX_CLAIMS])
                    if isinstance(notes, list)
                    else (),
                )
            )
        resolutions = arbitrate(tuple(proposals))
        return {
            "proposals": [proposal.as_dict() for proposal in proposals],
            "resolutions": [resolution.as_dict() for resolution in resolutions],
            # A single flag for a client that only wants "was there a real dispute".
            "conflicts": sum(
                1 for item in resolutions if item.verdict is Verdict.CONFLICTING
            ),
            # Never true from this route: arbitration decides which finding to believe,
            # never whether an action may run.
            "authorizes": False,
        }

    @app.post("/voiceos/guide")
    def voiceos_guide(request: Request, payload: dict[str, Any]) -> dict[str, Any]:
        """Which of the page's example phrasings this deployment would actually route.

        The command guide used to carry a hand-written "supported" column, and it was
        wrong: on a service with no laptop agent, half the listed phrases matched no
        rule at all and the next turn came back "I could not map that". A label that
        is typed in is a claim; this route makes it a *measurement*.

        It runs each phrase through exactly the planner the conversation uses — the
        same ``app.state.planner``, with the same registry filter — and reports what
        happened to it. Nothing is proposed, nothing is authorized, nothing runs;
        ``plan`` is a pure function of intent text and the live rule table.

        The phrases come from the caller so there is one list in the product, not two
        that drift. They are untrusted text like any other body: bounded in count and
        length, and echoed back only as the same string that was sent.
        """
        _throttle("voiceos", _credential_key(request))
        raw = payload.get("phrases")
        if not isinstance(raw, list) or not raw:
            raise HTTPException(status_code=400, detail="phrases must be a non-empty list")
        if len(raw) > GUIDE_MAX_PHRASES:
            raise HTTPException(
                status_code=400,
                detail=f"phrases must contain at most {GUIDE_MAX_PHRASES} entries",
            )
        phrases: list[str] = []
        for item in raw:
            if not isinstance(item, str) or not item.strip():
                raise HTTPException(status_code=400, detail="each phrase must be a non-empty string")
            if len(item) > GUIDE_MAX_PHRASE_CHARS:
                raise HTTPException(
                    status_code=400,
                    detail=f"each phrase must be at most {GUIDE_MAX_PHRASE_CHARS} characters",
                )
            phrases.append(item)

        results: list[dict[str, Any]] = []
        for phrase in phrases:
            plan = app.state.planner.plan(phrase)
            results.append({
                "phrase": phrase,
                # What the rule table proposes, and what survived the registry filter.
                # An empty list is the honest answer: no rule, or no capability.
                "actions": [action.type for action in plan.actions],
                "notes": list(plan.notes),
            })
        return {"phrases": results}

    # The shell's `state` is the only field that separates *configured* from *usable*.
    # A key the provider rejected still reads configured and implemented; without this
    # set the route would claim a model that every turn then refuses to be. Unknown
    # values are not errors: the shell has already folded unrecognised states into
    # `provider_unavailable`, so anything here is something the shell deliberately said
    # the call will still make.
    _PROVIDER_STATE_REFUSES = frozenset({
        "missing_key",
        "invalid_credentials",
        "rate_limited",
        "timeout",
        "provider_unavailable",
        "malformed",
    })

    @app.get("/voiceos/status")
    def voiceos_status(request: Request) -> dict[str, Any]:
        """Whether the next turn is answered by a model or by the deterministic planner.

        The distinction this route has to keep honest is *configured* versus *usable*.
        Under the desktop app the planner is always a ``desktop`` provider, because the
        Electron shell supplies a bridge whenever it can — but the user may have chosen
        no provider at all, or one whose credential was never entered. Constructing a
        provider object therefore proves nothing; the shell is asked, over the same
        authenticated socket, what it actually has. A call that cannot be verified is
        reported as the fallback, which is what the next turn will be.

        Even a verified provider is a claim about *configuration*: the per-turn note in
        ``/voiceos/messages`` is what proves a call went out and came back, and the UI
        appends those notes verbatim.
        """
        # Authentication is the process-wide middleware's job (API key, or a device
        # credential); this route adds nothing on top of it.
        note = str(getattr(app.state, "voiceos_llm_note", "") or "")
        provider = getattr(app.state, "voiceos_provider", None)
        config = getattr(app.state, "voiceos_llm_config", None)
        mode = "ai_model" if provider is not None else "deterministic"
        provider_name = str(
            getattr(provider, "name", "") or (config.provider if config else "")
        )
        model = str(getattr(provider, "model", "") or (config.model if config else ""))
        reason = "" if provider is not None else note
        # The shell's last verified connection state, when the shell is the provider.
        # Empty elsewhere: no bridge, nothing to verify against.
        provider_state = ""

        # The desktop provider's usability lives in the shell, not in this process.
        if provider is not None and provider_name == "desktop":
            bridge = getattr(app.state, "voiceos_bridge", None)
            verdict = {"usable": False, "detail": "the desktop model bridge did not answer"}
            if bridge is not None and getattr(bridge, "configured", False):
                try:
                    reply = model_bridge.status(bridge)
                except (BridgeError, BridgeUnavailable) as exc:
                    # A bridge that cannot answer is a fallback, and the reason is the
                    # one the client already wrote for a user to read.
                    verdict = {"usable": False, "detail": str(exc)}
                else:
                    state = str(reply.get("state", ""))
                    provider_state = state
                    # `configured` and `implemented` say the wiring exists; `state` says
                    # what the last contact with the provider produced. A key the
                    # provider rejected is still configured and implemented — only the
                    # state knows it will not answer.
                    ready = (
                        bool(reply.get("configured"))
                        and bool(reply.get("implemented"))
                        and state not in _PROVIDER_STATE_REFUSES
                    )
                    detail = "" if ready else (
                        "the desktop app has no usable provider configured"
                        if not reply.get("configured")
                        else "the configured provider cannot generate in this build"
                        if state in _PROVIDER_STATE_REFUSES
                        else ""
                    )
                    if state in _PROVIDER_STATE_REFUSES and not ready:
                        # The shell wrote this sentence for a user to read — it is the
                        # same table the header bar uses — so prefer it over the generic
                        # one above.
                        detail = str(reply.get("detail", "")) or detail
                    if ready and state not in ("ok", "connected"):
                        # A call will still go out — the mode is honest — but the
                        # connection has not been verified, and the chip's tooltip is
                        # where that caveat belongs.
                        detail = (
                            "the provider is configured but has not been verified; "
                            "press Test Connection in Settings"
                        )
                    verdict = {
                        "usable": ready,
                        "detail": detail,
                        "provider": str(reply.get("provider", "")),
                        "model": str(reply.get("model", "")),
                        "state": state,
                    }
            if verdict.get("usable"):
                provider_name = str(verdict.get("provider") or provider_name)
                model = str(verdict.get("model") or model)
            else:
                mode = "deterministic"
            # The detail is worth showing whether the mode changed or not: a refusing
            # state explains the fallback, an unverified-but-active one carries the
            # "press Test Connection" caveat into the chip's tooltip.
            reason = str(verdict.get("detail") or reason)

        return {
            "mode": mode,
            "mode_label": "AI model active" if mode == "ai_model" else "Deterministic fallback",
            "provider": provider_name,
            "model": model,
            # Only meaningful in deterministic mode: names what was asked for and why it
            # could not be used. Empty when nothing was configured at all.
            "reason": reason,
            # The shell's last verified connection state for the chosen provider, when
            # the shell is the provider. Safe metadata, not a credential.
            "state": provider_state,
            # What this process has *observed* of each provider, and what it would do
            # with the next request. Additive: a client that ignores it sees exactly the
            # response it saw before. It is here because "configured" and "answering"
            # diverge in ways a user needs to be able to see — an open circuit refuses
            # before sending, and that must not look like the provider going quiet.
            "trust": {
                "routing": _trust_routing_preview(voiceos_trust, provider_name),
                "providers": voiceos_trust.snapshot(),
                "budget": voiceos_trust.budget.snapshot(),
                # What this process has actually spent, and the ceiling it is under.
                # `tokens` and `cost` are null when unmeasured — a provider that does
                # not report usage makes the total unknown, never zero.
                "mission": (
                    voiceos_mission.snapshot()
                    if (voiceos_mission := getattr(app.state, "voiceos_mission", None))
                    else None
                ),
            },
        }

    def _trust_routing_preview(
        switch: TrustSwitch, provider_name: str
    ) -> dict[str, object]:
        """What the switch would decide for a *public* request to the chosen provider.

        A preview, not a promise: the real decision is made per request, with that
        request's classification. It is computed with the same function, so the two
        cannot disagree about anything except the privacy class — which is the one
        input this route cannot know.
        """
        if not provider_name:
            return {}
        endpoint, declared = "", ""
        bridge = getattr(app.state, "voiceos_bridge", None)
        if provider_name == "desktop" and bridge is not None and bridge.configured:
            from actionmesh.voiceos.llm import bridge_provenance

            endpoint, declared = bridge_provenance(bridge, timeout_s=1.0)()
        elif provider_name == "anthropic":
            from actionmesh.voiceos.llm import ANTHROPIC_ENDPOINT

            endpoint = ANTHROPIC_ENDPOINT
        from actionmesh.voiceos.trust_switch import Privacy

        return switch.route(
            configured=provider_name, privacy=Privacy.PUBLIC,
            endpoint=endpoint, declared=declared,
        ).as_dict()

    @app.get("/voiceos/conversation")
    def voiceos_conversation(request: Request) -> dict[str, Any]:
        actor = _voiceos_actor(request, {})
        # The operator view names its actor in the query; a credential does not need to.
        conversation = _voiceos_store().get_conversation(actor)
        out = conversation.to_dict()
        # Return-only: the chip on the voice page reads this, and it is the same
        # resolution the next turn will use. It is not persisted here -- selection
        # is written by the turn that changes it.
        target = _voiceos_selected_target(conversation)
        out["target_device"] = target.device_id
        out["target_name"] = target.name
        out["target_online"] = target.online
        out["target_candidates"] = [
            {"device_id": device_id, "name": name} for device_id, name in target.candidates
        ]
        out["target_reason"] = target.reason
        # The default, separately: "you have selected nothing" and "this service
        # serves X" are different facts, and collapsing them would make a selected
        # device look like a default or the reverse.
        fallback = _voiceos_default_target()
        out["default_target"] = fallback.device_id
        out["default_target_name"] = fallback.name
        return out

    @app.get("/voiceos/sessions")
    def voiceos_sessions(request: Request, limit: int = 20) -> list[dict[str, Any]]:
        if limit < 1 or limit > 100:
            raise HTTPException(status_code=400, detail="limit must be between 1 and 100")
        rows = _voiceos_store().list_sessions(_record_scope(request), limit=limit)
        return [
            {
                "session_id": row.session_id,
                "actor_id": row.actor_id,
                "request": row.request,
                "status": row.status,
                "steps": len(row.steps),
                "automatic_approval_execution_id": next(
                    (step.execution_id for step in row.steps if step.state == "awaiting_approval"),
                    "",
                ) if row.automatic else "",
                "settled": sum(1 for step in row.steps if step.settled),
                "updated_at": row.updated_at,
            }
            for row in rows
        ]

    @app.get("/voiceos/sessions/{session_id}")
    async def voiceos_session(request: Request, session_id: str) -> dict[str, Any]:
        session = _voiceos_load(session_id, _record_scope(request))
        # Fold any live step from its execution record first. This reads only -- it
        # cannot start anything -- but it is what stops a cancelled run from being
        # shown as still awaiting approval.
        if session_id not in active_voice_runs:
            session = app.state.voiceos_orchestrator.fold_records(session)
            _voiceos_store().save_session(session)
        out = session.to_dict()
        out["description"] = describe_session(session)
        # GoalGuard: what the *goal* looks like from what was observed, which is a
        # different question from what the steps did. It is computed here rather than
        # stored, because storing it would freeze an answer that a later observation
        # should be able to change. `unknown` is the honest default: no step's success
        # has ever counted as an observation of the goal.
        out["goal_evidence"] = _goal_evidence_view(session)
        # A receipt per settled execution: a portable statement of what that device
        # returned, checkable without this log. Issued on read rather than stored,
        # because it is derived from the record and storing it would create a second
        # thing that could drift from the execution it describes.
        out["receipts"] = _session_receipts(session)
        return out

    def _record_goal_verdict(session: TaskSession) -> None:
        """Write what GoalGuard concluded onto the bound goal, if it concluded anything.

        Only an answered verdict is written. ``UNKNOWN`` and ``PARTIAL`` leave the
        goal's ``satisfied`` as it was — ``None`` — because storing "unknown" in a
        field that means "observed true or false" would make every unanswered goal
        look answered. The evidence sentence carries the reason either way, so a
        reader can see why it is still open.
        """
        from actionmesh.voiceos.goalguard import GoalOutcome

        if session.goal is None:
            return
        verdict = evaluate_goal(session)
        if verdict.outcome in {GoalOutcome.MET, GoalOutcome.VIOLATED}:
            session.goal.satisfied = verdict.outcome is GoalOutcome.MET
        session.goal.evidence = verdict.reason

    def evaluate_goal(session: Any) -> Any:
        """GoalGuard's verdict for a session, from what its steps actually observed.

        One function used by both the read view and the recorded verdict, so the
        answer a client sees and the answer written to the goal cannot disagree.
        Nothing here re-reads the world: observation is the agent's job, and a
        condition nobody observed stays unanswered.
        """
        from actionmesh.voiceos.goalguard import ConditionObservation, evaluate

        observations: list[ConditionObservation] = []
        for step in session.steps:
            observed = step.observed or {}
            if step.state in {"succeeded", "succeeded_unverified"} and step.analysis == {}:
                # An action's own outcome is ``action_succeeded`` evidence and nothing
                # more. It becomes that kind explicitly, so a step's success can never
                # satisfy an app_running or file_exists condition by proximity.
                observations.append(
                    ConditionObservation(
                        kind="action_succeeded",
                        holds=True,
                        source=f"execution:{step.execution_id or step.index}",
                        detail=f"{step.action_type} reported success",
                    )
                )
            # A condition the action's own observation can speak to: an app launch that
            # reported the app now running is an ``app_running`` observation only when
            # the provider said so in its observed fields.
            if isinstance(observed, dict):
                for kind in ("app_running", "file_exists", "process_running"):
                    if observed.get(kind) is True:
                        observations.append(
                            ConditionObservation(
                                kind=kind,
                                holds=True,
                                source=f"observation:{step.execution_id or step.index}",
                                detail=str(observed.get(f"{kind}_detail") or ""),
                            )
                        )
                    elif observed.get(kind) is False:
                        observations.append(
                            ConditionObservation(
                                kind=kind,
                                holds=False,
                                source=f"observation:{step.execution_id or step.index}",
                                detail=str(observed.get(f"{kind}_detail") or ""),
                            )
                        )
        return evaluate(session.goal, tuple(observations))

    def _goal_evidence_view(session: Any) -> dict[str, Any]:
        """The goal's state as observation supports it, with the sources named.

        Conditions that map to something a step *observed* are evaluated from that
        observation; conditions that need a check nobody ran stay unanswered. Nothing
        here re-reads the world — observation is the agent's job — so a condition with
        no observation is reported as unknown rather than quietly assumed true.
        """
        return evaluate_goal(session).as_dict()

    def _session_receipts(session: Any) -> list[dict[str, Any]]:
        """One receipt per settled step that has an execution record.

        The receipt binds the execution id, the device the run was attributed to and a
        digest of the result that was recorded — nothing else. It makes no claim that
        the effect happened; that is what verification and GoalGuard are for, and a
        receipt that asserted it would be the executor certifying its own work.
        """
        from actionmesh.core.audit.receipt import issue

        rows: list[dict[str, Any]] = []
        for step in session.steps:
            if not step.execution_id or step.analysis:
                continue
            record = app.state.engine.record(step.execution_id)
            if record is None:
                continue
            receipt = issue(
                execution_id=step.execution_id,
                device_id=record.device_id or session.device_id,
                device_name=record.device_name,
                action_type=step.action_type,
                state=str(getattr(record.state, "value", record.state)),
                # The result is the record's own mapping, digested as stored. It is not
                # the step's client view, which drops fields; digesting a projection
                # would let a change to a dropped field go unnoticed.
                result=record.results,
                issued_at=(
                    record.finished_at.isoformat()
                    if record.finished_at is not None
                    else record.started_at.isoformat()
                ),
            )
            rows.append(receipt.as_dict())
        return rows

    @app.post("/voiceos/sessions/{session_id}/run")
    async def voiceos_session_run(
        request: Request, session_id: str, payload: dict[str, Any]
    ) -> dict[str, Any]:
        """Advance a session, one authorised step at a time. This is the press."""
        credential = getattr(request.state, "credential", None)
        _throttle("voiceos", _credential_key(request))
        session = _voiceos_load(session_id, _record_scope(request))
        if session_id in active_voice_runs:
            raise HTTPException(status_code=409, detail="this task is already running")
        # The deployment's standing policy. `run_policy` used to let a session carry a
        # policy from the request that created it, which is the same self-authorization
        # `/execute` no longer accepts: a caller that names its own rules is asking to be
        # judged by them.
        context = _context(
            payload,
            app.state.consent_store,
            credential=credential,
            credentials=app.state.credentials,
            policy=app.state.standing_policy,
        )
        store: VoiceOsStore = _voiceos_store()
        active_voice_runs.add(session_id)
        try:
            # Write the name of each execution to the step *before* awaiting it. If this
            # request dies mid-step, the session on disk still points at the run, and the
            # next reader can ask the durable record what became of it instead of guessing.
            session.automatic = payload.get("stop_on_unverified") is True
            outcome = await app.state.voiceos_orchestrator.advance(
                session, context, checkpoint=store.save_session,
                stop_on_unverified=session.automatic,
            )
            updated: TaskSession = outcome["session"]
            # GoalGuard closes the loop the whole pipeline exists for: the steps have
            # run, and now the question is whether the *goal* holds. Only observations
            # of the goal's own conditions count — a step's success is action evidence
            # and nothing more — so this can leave a completed session with an unmet or
            # unknown goal, which is the honest result and is recorded rather than
            # smoothed over.
            _record_goal_verdict(updated)
            store.save_session(updated)
            conversation = store.get_conversation(updated.actor_id)
            conversation.active_session_id = updated.session_id
            if outcome.get("references"):
                # Remember what was *observed*, so the next turn can say "the second one".
                conversation.references = list(outcome["references"])
            conversation.remember("voiceos", updated.summary or describe_session(updated))
            store.save_conversation(conversation)
            return updated.to_dict()
        finally:
            active_voice_runs.discard(session_id)

    @app.post("/voiceos/sessions/{session_id}/diagnose")
    async def voiceos_session_diagnose(
        request: Request, session_id: str, payload: dict[str, Any]
    ) -> dict[str, Any]:
        """Explain a log this session already read, through an ordinary read's output.

        Three things this route deliberately does **not** do:

        * It does not read the log. The log body only ever exists on the transient,
          process-local output channel of an authorised ``device.process.logs``
          execution, which this route draws from by that execution's id. There is no
          second path to a file here, and none is invented.
        * It does not spend an ActionMesh approval. Explaining evidence is not an
          action; there is nothing for the policy engine to authorise and nothing for
          a human to approve. What it *does* spend is a model call, so it is explicit
          and on its own route — the user pressing it is the consent to send the
          bounded excerpt.
        * It does not let the answer widen anything. The analysis is prose; the
          validator refuses an answer that asserts a risk, a permission or an approval,
          and nothing downstream treats the prose as a plan.
        """
        credential = getattr(request.state, "credential", None)
        _throttle("voiceos", _credential_key(request))
        # The execution's actor is the principal, computed exactly as the run route
        # computes it: a credential pins it, and the local operator is only local.
        # `_record_scope` would give `None` for the operator while the executions were
        # stamped with the actor named in the run body, so the transcript is read with
        # the two honest sources this route actually has.
        scope = _record_scope(request)
        session = _voiceos_load(session_id, scope)
        # The actor the executions were stamped with. A credential pins it; the local
        # operator is the session's own actor, not `None` — the transcript check in
        # `log_excerpt` is exact, and "the operator" is not a value any execution
        # carries.
        actor = (
            credential.actor_id
            if credential is not None
            else session.actor_id or "system"
        )
        step = last_log_step(session)
        if step is None:
            # Not an error: a session that has only proposed the work has nothing to
            # explain yet, and saying so is better than explaining an empty string.
            result = unobserved(
                "this session has not finished reading a log yet, so there is nothing "
                "to explain; run the plan first"
            )
            return _diagnosis_body(result, computer=session.device_id)
        excerpt, reason = log_excerpt(
            # The log body lives on the transient output channel, which `history()`
            # deliberately does not retain: it was never audited, persisted or replayed,
            # and asking for it by execution id draws only from the bounded in-memory
            # copy of that one execution.
            app.state.engine.events.transient(step.execution_id),
            execution_id=step.execution_id,
            actor=actor,
            device_id=step.device_id or session.device_id,
        )
        if reason:
            result = unobserved(reason)
            return _diagnosis_body(result, computer=session.device_id, step=step)
        # The question lives on the analysis step, not on the read: the read is just the
        # evidence, and the explanation is the separate thing asked for.
        asked = analysis_step(session)
        meta = asked.analysis if asked is not None else {}
        question = str(meta.get("question") or session.request or "").strip()
        computer = str(meta.get("computer") or session.device_id or "")
        # The analyst makes one blocking HTTPS call; this must not happen on the loop.
        result = await asyncio.to_thread(
            analyze,
            question=question,
            excerpt=excerpt,
            analyst=app.state.voiceos_analyst,
            analyst_note=str(app.state.voiceos_analyst_note or ""),
            computer=computer,
            source=step.label,
        )
        body = _diagnosis_body(result, computer=computer, step=step)
        if asked is not None and result.status == "diagnosed":
            # The analysis step counts as answered only when a *cause or fix* was
            # actually produced. An "unavailable" answer is not an explanation, and
            # recording it as one would make the session's status line claim a finding
            # the system never made.
            asked.analysis["result"] = str(body["description"])
            session.touch()
            _voiceos_store().save_session(session)
        # The spoken sentence is the answer; the record of it is remembered so the next
        # turn ("what was the error again?") is answered from what was said, not rerun.
        conversation = _voiceos_store().get_conversation(session.actor_id)
        conversation.remember("voiceos", body["description"])
        _voiceos_store().save_conversation(conversation)
        return body

    @app.post("/voiceos/sessions/{session_id}/cancel")
    def voiceos_session_cancel(request: Request, session_id: str) -> dict[str, Any]:
        _throttle("cancel", _credential_key(request))
        session = _voiceos_load(session_id, _record_scope(request))
        execution_id = app.state.voiceos_orchestrator.request_cancel(session)
        if not execution_id:
            return {
                "status": "nothing_running",
                "execution_id": "",
                "detail": "no step of this session is live, so there is nothing to stop",
            }
        # Requested, not confirmed. Whether it stopped is answered by the record on the
        # next read, exactly as the cancel route itself promises.
        return {"status": "requested", "execution_id": execution_id}

    continuum = Continuum(
        str(Path(app_config.audit_db).with_name("continuum.db")) if app_config.audit_db else ":memory:",
        app.state.voiceos_orchestrator,
        lambda: _context(
            {"actor": {"id": "voiceos-local"}},
            app.state.consent_store,
            # The operator's standing policy. Without this the GoalContract loop and
            # every mission dispatched with the fail-closed default, so a configured
            # deployment behaved exactly like an unconfigured one.
            policy=app.state.standing_policy,
        ),
        _voiceos_local_device_id,
    )
    app.state.continuum = continuum
    goal_database = (
        str(Path(app_config.audit_db).with_name("continuum.db"))
        if app_config.audit_db else ":memory:"
    )
    project_goal_store = ProjectGoalStore(goal_database)
    app.state.project_goal_store = project_goal_store

    if app.state.mission_store is not None:
        # The observer runs the registered observation capabilities through the same
        # continuum runner every other action uses, so a mission's read is subject to
        # the same policy, executor and verifier as anything else.
        observer = RuntimeObserver(
            continuum=app.state.continuum,
            registry=engine.registry,
            resolve=_resolve_mission_resource(app.state),
            device_id=_voiceos_local_device_id(),
        )
        # The repair adapters. Authorization asks the policy engine as the actor the
        # plain GoalContract monitor uses; dispatch is the same continuum runner every
        # other action goes through, so a recovery cannot do anything an ordinary
        # action could not. The engine carries its own policy engine, which is the one
        # that decides at dispatch — an injected engine has no module-level local here,
        # and asking a different one would authorise things the run then refuses.
        authorizer = PolicyAuthorizer(
            engine=engine.engine,
            registry=engine.registry,
            consent_store=app.state.consent_store,
            actor_id="voiceos-local",
            continuum=app.state.continuum,
        )
        executor = ContinuumExecutor(continuum=app.state.continuum,
                                     device_id=_voiceos_local_device_id())
        resolver = _resolve_mission_resource(app.state)

        def describe_target(mission: Any, action_type: str = "") -> dict[str, Any] | None:
            """Which service, and which definition revision, a repair would act on.

            Read from the project store at proposal time. The revision recorded here is
            what an approval binds to and what the dispatch boundary later compares
            against — so a definition replaced while the decision was pending is a
            refusal, not a launch under the old approval.
            """
            del action_type
            contract = str(mission.success_conditions[0].get("kind")
                           if mission.success_conditions else "")
            if contract not in {"http_service", "managed_process"}:
                return None
            resource = mission.resources[0] if mission.resources else ""
            store = getattr(app.state, "project_goal_store", None)
            if store is None:
                return None
            service = store.get_service(resource)
            if service is None and mission.project_id:
                matches = [row for row in store.list_services(mission.project_id)
                           if str(row.get("name") or "") == resource]
                service = matches[0] if len(matches) == 1 else None
            if service is None:
                return None
            return {
                "service_id": service["service_id"],
                "revision": int(service.get("revision") or 1),
                "digest": service.get("revision_digest") or "",
            }

        def target_for(mission: Any, action_type: str = "") -> dict[str, Any] | None:
            """Arguments for one capability, shaped by which capability it is.

            ``action_type`` matters: a start needs the command the service was
            registered with, while a status needs its health path. The proposal path
            resolves per candidate and passes the candidate here.
            """
            contract = str(mission.success_conditions[0].get("kind")
                           if mission.success_conditions else "")
            resource = mission.resources[0] if mission.resources else ""
            parameters, _expected = resolver(mission, contract, resource, action_type)
            return parameters

        mission_readiness_s = float(getattr(app_config, "mission_readiness_s", 0.0) or 0.0)
        # Kept on the app so the settle path (which runs after an approved dispatch) can
        # apply the same start-up grace the recovery runner uses.
        app.state.mission_readiness_s = mission_readiness_s
        def dependency_check(mission: Any) -> dict[str, Any] | None:
            """A declared dependency of this mission's resource that is observed down.

            Reads the live service status once, so the dependency's state is from the
            same moment as the observation that found this one broken. A status read
            that fails says nothing about the dependency and does not block a repair.
            """
            from actionmesh.voiceos.resourcegraph import (
                blocking_dependency,
                observed_service_states,
                states_by_service_id,
            )

            resource = mission.resources[0] if mission.resources else ""
            service = project_goal_store.get_service(resource)
            if service is None and mission.project_id:
                matches = [
                    row for row in project_goal_store.list_services(mission.project_id)
                    if str(row.get("name") or "") == resource
                ]
                service = matches[0] if len(matches) == 1 else None
            if service is None or not service.get("depends_on"):
                return None
            try:
                status = _service_status_now(app.state.continuum, _voiceos_local_device_id())
            except Exception as exc:
                # Recorded on the runner, not swallowed: a gate that cannot look must
                # be distinguishable from one that looked and found nothing, or the
                # protection can be disabled entirely without anyone noticing.
                app.state.mission_dependency_error = f"{type(exc).__name__}: {exc}"
                return None
            app.state.mission_dependency_error = ""
            siblings = project_goal_store.list_services(service["project_id"])
            states = states_by_service_id(observed_service_states(status), siblings)
            blocked = blocking_dependency(
                project_goal_store, service=service, observed_states=states,
            )
            app.state.mission_dependency_last = {
                "resource": resource, "depends_on": list(service["depends_on"]),
                "observed": states, "blocked": bool(blocked),
            }
            return blocked

        recovery_runner = RecoveryRunner(
            store=app.state.mission_store,
            observer=observer.observe,
            execute=executor,
            authorize=authorizer,
            clock=time.time,
            readiness_grace_s=mission_readiness_s,
            dependency_check=dependency_check,
        )
        coordinator = Coordinator(
            app.state.mission_store,
            observer=observer.observe,
            holder=f"coordinator-{os.getpid()}",
            recovery=recovery_runner,
            known=engine.registry.has,
            resolve_target=target_for,
            checks=lambda action_type, params: check_params(
                engine.registry.get(action_type), params
            ),
            readiness_hold_s=mission_readiness_s,
            describe_target=describe_target,
            # The configured observation interval. Without this the coordinator ran on
            # its class default (30s) whatever the operator set, so a mission scheduled
            # every second was in fact polled every thirty — and a mission whose service
            # had failed kept its old "met" verdict for half a minute.
            interval_s=float(getattr(app.state, "mission_interval_s", 0.0) or 30.0),
        )
        app.state.mission_coordinator = coordinator
        app.state.mission_observer = observer
        app.state.mission_recovery = recovery_runner
        #: Kept so the approval route can re-authorise a repair against the actor's
        #: *current* grants, which the engine's stored context cannot see.
        app.state.mission_authorizer = authorizer
        # Keep the resource graph current from the registrations this deployment already
        # has, so "what depends on this service" has an answer built from records rather
        # than guesses.
        from actionmesh.voiceos.resourcegraph import population as populate_resources

        def populate_graph() -> dict[str, Any]:
            return populate_resources(
                project_goal_store, now=time.time(),
                device_id=_voiceos_local_device_id(),
            )

        coordinator.populate_graph = populate_graph

    laptop_provider = next(
        (item for item in getattr(engine, "providers", ()) if isinstance(item, LaptopProvider)), None,
    )
    if laptop_provider is not None:
        laptop_provider.managed_service_lookup = project_goal_store.get_service

    def _goal_view(goal: dict[str, Any]) -> dict[str, Any]:
        observed_at = goal.get("last_observed_at")
        if goal.get("current_observation") != "UNKNOWN" and isinstance(observed_at, str):
            try:
                freshness_deadline = datetime.fromisoformat(observed_at) + timedelta(
                    seconds=int(goal["interval_seconds"]),
                )
                if datetime.now(UTC) > freshness_deadline:
                    return {**goal, "current_observation": "STALE", "observation_fresh": False}
            except (ValueError, TypeError, KeyError):
                return {**goal, "current_observation": "UNKNOWN", "observation_fresh": False}
        return {**goal, "observation_fresh": goal.get("current_observation") != "UNKNOWN"}

    def _continuum_local(request: Request) -> None:
        if not _is_local(request) or getattr(request.state, "credential", None) is not None:
            raise HTTPException(status_code=403, detail="Continuum is local operator only")

    @app.get("/continuum")
    async def continuum_get(request: Request) -> dict[str, Any] | None:
        _continuum_local(request)
        goal = continuum.read()
        if goal and goal["observed_at"] and goal["observation"] == "VERIFIED":
            from datetime import UTC, datetime

            age = datetime.now(UTC) - datetime.fromisoformat(goal["observed_at"])
            if age.total_seconds() > 2 * goal["contract"]["interval"]:
                goal["observation"] = "STALE"
        return goal

    @app.post("/continuum")
    async def continuum_save(request: Request, contract: GoalContract) -> dict[str, Any]:
        _continuum_local(request)
        async with continuum.lock:
            existing = continuum.read()
            if existing is None:
                device = _voiceos_local_device_id()
                if not device:
                    raise HTTPException(status_code=409, detail="Enable the local laptop agent first")
                goal = GoalState(contract=contract, device_id=device)
            else:
                goal = GoalState.model_validate(existing)
                changed_target = (goal.contract.invariant, goal.contract.resource, goal.contract.expected) != (
                    contract.invariant, contract.resource, contract.expected,
                )
                if changed_target:
                    if goal.pending or goal.stop_pending:
                        raise HTTPException(status_code=409, detail="Resolve the pending repair first")
                    goal = GoalState(contract=contract, device_id=goal.device_id)
                else:
                    goal.contract = contract
                    goal.revision += 1
            continuum.event(goal, "INITIALIZING" if contract.enabled else "DISABLED",
                            "Monitoring enabled" if contract.enabled else "Monitoring disabled")
            return goal.model_dump()

    @app.post("/continuum/check")
    async def continuum_check(request: Request) -> dict[str, Any] | None:
        _continuum_local(request)
        await continuum.tick()
        return continuum.read()

    @app.post("/continuum/stop-demo")
    async def continuum_stop_demo(request: Request) -> dict[str, Any]:
        _continuum_local(request)
        async with continuum.lock:
            saved = continuum.read()
            if (not saved or saved["contract"]["invariant"] != "server_health"
                or saved["state"] not in {"HEALTHY", "RECOVERED"}
                or saved["pending"] or saved["stop_pending"]):
                raise HTTPException(status_code=409, detail="Verify the dedicated service first")
            goal = GoalState.model_validate(saved)
            step = await continuum.run_action(goal, "device.server.stop", {"name": CONTINUUM_NAME})
            return {"state": step.state, "execution_id": step.execution_id, "error": step.error}

    # -- Versioned Projects and Goal Contracts ----------------------------
    # These records are independent of the legacy single-goal Continuum row above.
    # Every observed action still enters through VoiceOS -> orchestrator -> engine.
    def _projects_local(request: Request) -> None:
        _continuum_local(request)

    @app.get("/api/v1/projects")
    async def projects_list(request: Request) -> dict[str, Any]:
        _projects_local(request)
        rows = project_goal_store.list_projects()
        return {"projects": rows, "selected": project_goal_store.selected_project()}

    @app.post("/api/v1/projects")
    async def projects_register(request: Request, payload: dict[str, Any]) -> dict[str, Any]:
        _projects_local(request)
        if "grants" in payload:
            raise HTTPException(status_code=400, detail="permission grants are server-side")
        if set(payload) - {"path", "name"}:
            raise HTTPException(status_code=422, detail="only path and name are accepted")
        raw_path = payload.get("path")
        if not isinstance(raw_path, str) or not raw_path.strip():
            raise HTTPException(status_code=422, detail="path must be workspace-relative")
        workspace = _parallel_workspace()
        try:
            if raw_path.strip() == ".":
                relative, absolute = "", workspace.root
            else:
                target = workspace.resolve(raw_path, must_exist=True)
                relative, absolute = target.relative, target.absolute
            if not os.path.isdir(absolute):
                raise HTTPException(status_code=422, detail="project path must be a directory")
        except HTTPException:
            raise
        except Exception as exc:
            raise HTTPException(status_code=422, detail="project path is outside the approved workspace") from exc
        from actionmesh.agent.projects import kinds_of, scripts_of

        kinds = list(kinds_of(absolute))
        name = str(payload.get("name") or os.path.basename(absolute) or "Workspace")[:120].strip()
        try:
            project = project_goal_store.register_project(
                name=name, root=relative, kind=kinds[0] if kinds else "folder",
                kinds=kinds, scripts=scripts_of(absolute), owner_id="voiceos-local",
            )
        except sqlite3.IntegrityError as exc:
            raise HTTPException(status_code=409, detail="this workspace path is already registered") from exc
        return {**project, "location": absolute}

    @app.post("/api/v1/projects/{project_id}/select")
    async def projects_select(request: Request, project_id: str) -> dict[str, Any]:
        _projects_local(request)
        project = project_goal_store.select_project(project_id)
        if project is None:
            raise HTTPException(status_code=404, detail="project not found")
        workspace = _parallel_workspace()
        return {**project, "location": os.path.join(workspace.root, project["root"])}

    @app.get("/api/v1/projects/{project_id}/services")
    async def project_services_list(request: Request, project_id: str) -> dict[str, Any]:
        _projects_local(request)
        if project_goal_store.get_project(project_id) is None:
            raise HTTPException(status_code=404, detail="project not found")
        return {"services": project_goal_store.list_services(project_id)}

    @app.post("/api/v1/projects/{project_id}/services/{service_id}/actions")
    async def project_service_action(
        request: Request, project_id: str, service_id: str, payload: dict[str, Any],
    ) -> dict[str, Any]:
        _projects_local(request)
        if set(payload) != {"operation"} or payload.get("operation") not in {"start", "stop"}:
            raise HTTPException(status_code=422, detail="operation must be start or stop")
        project = project_goal_store.get_project(project_id)
        service = project_goal_store.get_service(service_id)
        if project is None or project["archived_at"] is not None:
            raise HTTPException(status_code=404, detail="project not found")
        if service is None or service["project_id"] != project_id:
            raise HTTPException(status_code=404, detail="registered service not found in this project")
        device_id = _voiceos_local_device_id()
        provider = next(
            (item for item in getattr(app.state.engine, "providers", ()) if isinstance(item, LaptopProvider)),
            None,
        )
        if not device_id or provider is None:
            raise HTTPException(status_code=409, detail="the laptop agent is unavailable")
        if payload["operation"] == "start":
            known = provider.processes.find_server(service["name"])
            if known is not None and known.state == "running":
                observed = provider.processes.observe(known)
                if observed != ProcessObservation.GONE:
                    raise HTTPException(
                        status_code=409,
                        detail="the service is already running or its process identity is uncertain",
                    )
            try:
                workspace = _parallel_workspace()
                workdir = workspace.resolve(service["working_directory"] or ".", must_exist=True)
                if not os.path.isdir(workdir.absolute):
                    raise ValueError("working directory is not a directory")
            except Exception as exc:
                raise HTTPException(status_code=409, detail="service working directory is unavailable") from exc
            action_type = "device.server.start"
            parameters = {
                "name": service["name"], "command": service["command"],
                "arguments": service["arguments"], "working_directory": service["working_directory"],
                "port": service["port"],
            }
        else:
            process = provider.processes.find_server(service["name"])
            provider.processes.reap()
            if (process is None or process.state != "running"
                or provider.processes.observe(process) != ProcessObservation.RUNNING):
                raise HTTPException(
                    status_code=409,
                    detail="the agent cannot prove it started this process; refusing to stop an unknown listener",
                )
            action_type = "device.server.stop"
            parameters = {"name": process.label}
        probe = GoalState(
            contract=GoalContract(description=f"{payload['operation'].title()} managed service {service['name']}"),
            device_id=device_id,
        )
        step = await continuum.run_action(probe, action_type, parameters)
        project_goal_store.record_service_event(
            service_id, event_type=f"service.control.{step.state}",
            detail=f"Managed service {payload['operation']} action: {step.state}",
            execution_id=step.execution_id,
        )
        return {
            "project_id": project_id, "service_id": service_id,
            "operation": payload["operation"], "state": step.state,
            "execution_id": step.execution_id, "verified": step.verified, "error": step.error,
        }

    def _laptop_provider_now() -> LaptopProvider | None:
        """The provider whose command policy judges a service definition.

        Read at call time rather than captured once: the engine is built during app
        construction, and a closure over a provider from before that would validate
        against a different policy than the one that will actually launch the program.
        """
        return next(
            (item for item in getattr(app.state.engine, "providers", ())
             if isinstance(item, LaptopProvider)),
            None,
        )

    @app.post("/api/v1/projects/{project_id}/services")
    async def project_services_register(
        request: Request, project_id: str, payload: dict[str, Any],
    ) -> dict[str, Any]:
        _projects_local(request)
        if "grants" in payload:
            raise HTTPException(status_code=400, detail="permission grants are server-side")
        fields = _validated_service_fields(
            payload, store=project_goal_store, provider=_laptop_provider_now(),
            workspace=_parallel_workspace(),
            project_id=project_id, require=("name", "command", "port"), partial=False,
        )
        name = fields.pop("name")
        try:
            return project_goal_store.register_service(
                project_id=project_id, owner_id="voiceos-local", name=name, **fields,
            )
        except sqlite3.IntegrityError as exc:
            raise HTTPException(status_code=409, detail="service name already exists for this project") from exc

    @app.post("/api/v1/projects/{project_id}/services/{service_id}/revision")
    def project_services_revise(
        request: Request, project_id: str, service_id: str, payload: dict[str, Any],
    ) -> dict[str, Any]:
        """Replace a registered service's definition, as a new immutable revision.

        Changing what a service runs is its own authority: an actor who may start and
        stop the server is not thereby allowed to redefine the program that will be
        launched next. The new definition is validated exactly as registration is — the
        same helper, so the two paths cannot drift — and it is never launched: updating
        a definition is a configuration change, and starting it remains a separate,
        separately authorised operation.

        A caller that supplies this service's *current* revision must be talking about
        the definition it just read; if anything changed in between, the update is
        refused rather than silently applied on top of someone else's change.
        """
        _projects_local(request)
        if "grants" in payload:
            raise HTTPException(status_code=400, detail="permission grants are server-side")
        service = project_goal_store.get_service(service_id)
        if service is None or service["project_id"] != project_id:
            raise HTTPException(status_code=404, detail="service not found")
        _require_permission(request, "device.server.define", project_id=project_id)
        supplied = {key: value for key, value in payload.items() if key != "reason"}
        expected_revision = supplied.pop("expected_revision", None)
        if expected_revision is not None:
            if type(expected_revision) is not int:
                raise HTTPException(status_code=422, detail="expected_revision must be an integer")
            if expected_revision != int(service.get("revision") or 1):
                raise HTTPException(
                    status_code=409,
                    detail=(
                        f"the service is at revision {service.get('revision') or 1}, not "
                        f"{expected_revision}; read it again before changing it"
                    ),
                )
        fields = _validated_service_fields(
            supplied, store=project_goal_store, provider=_laptop_provider_now(),
            workspace=_parallel_workspace(),
            project_id=project_id, require=(), partial=True,
            current=service, forbid={"name"},
        )
        reason = str(payload.get("reason") or "")[:400]
        try:
            revised = project_goal_store.revise_service(
                service_id, fields, actor_id=_actor_for(request), reason=reason,
            )
        except ValueError as exc:
            raise HTTPException(status_code=422, detail=str(exc)) from exc
        app.state.audit.append(
            kind="event",
            actor=_actor_for(request),
            subject=service_id,
            result="revised",
            reason=reason,
            payload={
                "event_type": "service.definition_revised",
                "data": {
                    "service_id": service_id, "project_id": project_id,
                    "from_revision": int(service.get("revision") or 1),
                    "to_revision": int(revised.get("revision") or 1),
                    "changed_fields": sorted(fields),
                    "reason": reason,
                },
            },
        )
        return revised

    @app.get("/api/v1/projects/{project_id}/services/{service_id}/revisions")
    def project_services_revisions(
        request: Request, project_id: str, service_id: str,
    ) -> dict[str, Any]:
        """The definition history of one service, newest first.

        Each revision is immutable, so this is what a receipt or an incident can cite
        without the definition having moved underneath it.
        """
        _projects_local(request)
        service = project_goal_store.get_service(service_id)
        if service is None or service["project_id"] != project_id:
            raise HTTPException(status_code=404, detail="service not found")
        return {
            "service_id": service_id,
            "current_revision": int(service.get("revision") or 1),
            "current_digest": service.get("revision_digest") or "",
            "revisions": project_goal_store.list_service_revisions(service_id),
        }

    @app.get("/api/v1/projects/{project_id}/resources")
    def project_resources(request: Request, project_id: str) -> dict[str, Any]:
        """The resource relationships this project's own registrations establish.

        Scoped by construction: only edges whose source is one of this project's
        services are returned, so a node key from another project can never be reached
        by editing the path. Provenance travels with every edge, because "configured"
        and "inferred" are different claims and a reader must be able to tell them
        apart — an inferred relationship never authorises a repair.

        Read-only. It reads what the coordinator already populated; it never writes.
        """
        _projects_local(request)
        project = project_goal_store.get_project(project_id)
        if project is None or project["archived_at"] is not None:
            raise HTTPException(status_code=404, detail="project not found")
        allowed = {
            str(row["service_id"]) for row in project_goal_store.list_services(project_id)
        }
        # The stored payload is a nested dict (`source: {kind, identity, …}`), not the
        # flat `source_key` the SQL columns use. Filtering on the column name returned
        # nothing at all — every project looked like it had no relationships.
        edges = [
            edge for edge in project_goal_store.resource_edges()
            if str((edge.get("source") or {}).get("identity") or "") in allowed
        ]
        return {
            "project_id": project_id,
            "edges": edges,
            "count": len(edges),
            "services": [
                {"service_id": row["service_id"], "name": row["name"],
                 "revision": int(row.get("revision") or 1),
                 "depends_on": list(row.get("depends_on") or [])}
                for row in project_goal_store.list_services(project_id)
            ],
        }

    @app.get("/api/v1/projects/{project_id}/status")
    async def projects_status(request: Request, project_id: str) -> dict[str, Any]:
        _projects_local(request)
        project = project_goal_store.get_project(project_id)
        if project is None or project["archived_at"] is not None:
            raise HTTPException(status_code=404, detail="project not found")
        device_id = _voiceos_local_device_id()
        if not device_id:
            raise HTTPException(status_code=409, detail="the laptop agent is unavailable")
        workspace = _parallel_workspace()
        target = project["root"] or "."
        probe = GoalState(
            contract=GoalContract(description=f"Inspect {project['name'][:80]}"),
            device_id=device_id,
        )
        step = await continuum.run_action(probe, "device.project.status", {"project": target})
        return {
            "project_id": project_id,
            "location": os.path.join(workspace.root, project["root"]),
            "execution_id": step.execution_id,
            "state": step.state,
            "verified": step.verified,
            "status": step.observed,
            "error": step.error,
        }

    @app.get("/api/v1/projects/{project_id}/tasks")
    async def project_tasks_list(request: Request, project_id: str) -> dict[str, Any]:
        _projects_local(request)
        project = project_goal_store.get_project(project_id)
        if project is None:
            raise HTTPException(status_code=404, detail="project not found")
        tasks = project_goal_store.list_tasks(project_id)
        root = project["root"].strip("/")
        for task in tasks:
            stored = task["working_directory"]
            task["project_working_directory"] = (
                stored[len(root):].lstrip("/") or "." if root and (stored == root or stored.startswith(root + "/"))
                else stored
            )
        return {"tasks":tasks}

    @app.get("/api/v1/projects/{project_id}/tasks/{task_id}")
    async def project_task_get(request: Request, project_id: str, task_id: str) -> dict[str, Any]:
        _projects_local(request)
        task = project_goal_store.get_task(task_id)
        if task is None or task["project_id"] != project_id:
            raise HTTPException(status_code=404, detail="task not found")
        project = project_goal_store.get_project(project_id)
        if project is not None:
            root = project["root"].strip("/")
            stored = task["working_directory"]
            task["project_working_directory"] = (
                stored[len(root):].lstrip("/") or "." if root and (stored == root or stored.startswith(root + "/"))
                else stored
            )
        return {"task":task,"revision":project_goal_store.get_task_revision(task_id, task["revision"])}

    @app.get("/api/v1/projects/{project_id}/tasks/{task_id}/revisions")
    async def project_task_revisions(request: Request, project_id: str, task_id: str) -> dict[str, Any]:
        _projects_local(request)
        task = project_goal_store.get_task(task_id)
        if task is None or task["project_id"] != project_id:
            raise HTTPException(status_code=404, detail="task not found")
        return {"revisions":project_goal_store.list_task_revisions(task_id)}

    @app.post("/api/v1/projects/{project_id}/tasks")
    async def project_tasks_create(request: Request, project_id: str, payload: dict[str, Any]) -> dict[str, Any]:
        _projects_local(request)
        project = project_goal_store.get_project(project_id)
        if project is None or project["archived_at"] is not None:
            raise HTTPException(status_code=404, detail="project not found")
        allowed = {"name", "category", "command", "arguments", "working_directory", "timeout_seconds",
                   "output_limit", "expected_exit_code", "artifact_path", "expected_sha256", "service_id"}
        if set(payload) - allowed or not {"name", "category", "command"}.issubset(payload):
            raise HTTPException(status_code=422, detail="invalid registered task fields")
        name, category, command = payload["name"], payload["category"], payload["command"]
        args = payload.get("arguments", [])
        workdir = payload.get("working_directory", ".")
        timeout = payload.get("timeout_seconds", 120)
        output_limit = payload.get("output_limit", 65536)
        expected = payload.get("expected_exit_code", 0)
        artifact = payload.get("artifact_path", "")
        expected_sha256 = payload.get("expected_sha256", "")
        service_id = payload.get("service_id", "")
        if not isinstance(name, str) or not name.strip() or len(name) > 80:
            raise HTTPException(status_code=422, detail="name must be 1..80 characters")
        if category not in {"build", "test", "lint", "type_check", "validation", "inspection"}:
            raise HTTPException(status_code=422, detail="unsupported task category")
        if not isinstance(command, str) or not command.strip() or not isinstance(args, list) or len(args) > 64 \
                or any(not isinstance(arg, str) or len(arg) > 4096 for arg in args):
            raise HTTPException(status_code=422, detail="command and structured string arguments are required")
        if not isinstance(workdir, str) or workdir.startswith("/") or ".." in Path(workdir).parts:
            raise HTTPException(status_code=422, detail="working directory must stay inside project")
        if type(timeout) is not int or not 1 <= timeout <= 900 or type(output_limit) is not int or not 1024 <= output_limit <= 65536:
            raise HTTPException(status_code=422, detail="timeout/output bounds are invalid")
        if (type(expected) is not int or not isinstance(artifact, str) or not isinstance(expected_sha256, str)
                or not isinstance(service_id, str)):
            raise HTTPException(status_code=422, detail="verification configuration is invalid")
        if artifact and (artifact.startswith("/") or ".." in Path(artifact).parts or "\x00" in artifact):
            raise HTTPException(status_code=422, detail="artifact path must stay inside the project")
        if expected_sha256 and (len(expected_sha256) != 64 or any(ch not in "0123456789abcdefABCDEF" for ch in expected_sha256)
                                or not artifact):
            raise HTTPException(status_code=422, detail="expected SHA-256 must be 64 hex characters and have an artifact path")
        if service_id:
            service = project_goal_store.get_service(service_id)
            if service is None or service["project_id"] != project_id:
                raise HTTPException(status_code=422, detail="verification service must be registered to this project")
        provider = next((p for p in getattr(app.state.engine, "providers", ()) if isinstance(p, LaptopProvider)), None)
        if provider is None or provider.command_policy is None:
            raise HTTPException(status_code=409, detail="shell capability is disabled or command policy unavailable")
        relative = "/".join(part for part in (project["root"], workdir) if part and part != ".")
        try:
            target = _parallel_workspace().resolve(relative or ".", must_exist=True)
            if not os.path.isdir(target.absolute):
                raise ValueError("not directory")
        except Exception as exc:
            raise HTTPException(status_code=422, detail="working directory unavailable inside project") from exc
        if provider.command_policy.evaluate(command, args, working_directory=target.absolute).refused:
            raise HTTPException(status_code=422, detail="command refused by configured laptop allowlist")
        try:
            task = project_goal_store.register_task(project_id=project_id,name=name.strip(),category=category,
                command=command.strip(),arguments=args,working_directory=relative,timeout_seconds=timeout,
                output_limit=output_limit,expected_exit_code=expected,artifact_path=artifact,
                expected_sha256=expected_sha256.lower(),service_id=service_id,actor_id="voiceos-local")
        except sqlite3.IntegrityError as exc:
            raise HTTPException(status_code=409, detail="task name already exists for this project") from exc
        return task

    @app.put("/api/v1/projects/{project_id}/tasks/{task_id}")
    async def project_task_update(request: Request, project_id: str, task_id: str,
                                  payload: dict[str, Any]) -> dict[str, Any]:
        _projects_local(request)
        project, current = project_goal_store.get_project(project_id), project_goal_store.get_task(task_id)
        if project is None or project["archived_at"] is not None:
            raise HTTPException(status_code=404, detail="project not found")
        if current is None or current["project_id"] != project_id:
            raise HTTPException(status_code=404, detail="task not found")
        if not current["enabled"]:
            raise HTTPException(status_code=409, detail="disabled task cannot be edited; re-enable it first")
        if type(payload.get("revision")) is not int or payload["revision"] != current["revision"]:
            raise HTTPException(status_code=409, detail="task revision is stale; refresh before editing")
        editable = {"name", "category", "command", "arguments", "working_directory", "timeout_seconds",
                    "output_limit", "expected_exit_code", "artifact_path", "expected_sha256", "service_id"}
        if set(payload) - (editable | {"revision"}):
            raise HTTPException(status_code=422, detail="unknown task fields")
        stored_workdir = current["working_directory"]
        project_root = project["root"].strip("/")
        project_workdir = (
            stored_workdir[len(project_root):].lstrip("/") or "."
            if project_root and (stored_workdir == project_root or stored_workdir.startswith(project_root + "/"))
            else stored_workdir
        )
        definition = {key:current[key] for key in editable}
        definition["working_directory"] = project_workdir
        definition.update({key:value for key,value in payload.items() if key in editable})
        name, category, command = definition["name"], definition["category"], definition["command"]
        args, workdir = definition["arguments"], definition["working_directory"]
        if not isinstance(name, str) or not name.strip() or len(name) > 80:
            raise HTTPException(status_code=422, detail="name must be 1..80 characters")
        if category not in {"build", "test", "lint", "type_check", "validation", "inspection"}:
            raise HTTPException(status_code=422, detail="unsupported task category")
        if not isinstance(command, str) or not command.strip() or not isinstance(args, list) or len(args) > 64 \
                or any(not isinstance(arg, str) or len(arg) > 4096 for arg in args):
            raise HTTPException(status_code=422, detail="command and structured string arguments are required")
        if not isinstance(workdir, str) or workdir.startswith("/") or ".." in Path(workdir).parts:
            raise HTTPException(status_code=422, detail="working directory must stay inside project")
        if (type(definition["timeout_seconds"]) is not int or not 1 <= definition["timeout_seconds"] <= 900
                or type(definition["output_limit"]) is not int or not 1024 <= definition["output_limit"] <= 65536
                or type(definition["expected_exit_code"]) is not int):
            raise HTTPException(status_code=422, detail="timeout/output/exit settings are invalid")
        artifact, expected_sha, service_id = definition["artifact_path"], definition["expected_sha256"], definition["service_id"]
        if not isinstance(artifact, str) or (artifact and (artifact.startswith("/") or ".." in Path(artifact).parts or "\x00" in artifact)):
            raise HTTPException(status_code=422, detail="artifact path must stay inside project")
        if not isinstance(expected_sha, str) or (expected_sha and
                (len(expected_sha) != 64 or any(ch not in "0123456789abcdefABCDEF" for ch in expected_sha) or not artifact)):
            raise HTTPException(status_code=422, detail="expected SHA-256 is invalid")
        if not isinstance(service_id, str):
            raise HTTPException(status_code=422, detail="service_id must be a registered service identifier")
        if service_id:
            service = project_goal_store.get_service(service_id)
            if service is None or service["project_id"] != project_id:
                raise HTTPException(status_code=422, detail="verification service must be registered to this project")
        relative = "/".join(part for part in (project["root"], workdir) if part and part != ".")
        try:
            target = _parallel_workspace().resolve(relative or ".", must_exist=True)
            if not os.path.isdir(target.absolute):
                raise ValueError("not a directory")
        except Exception as exc:
            raise HTTPException(status_code=422, detail="working directory unavailable inside project") from exc
        provider = next((p for p in getattr(app.state.engine, "providers", ()) if isinstance(p, LaptopProvider)), None)
        if provider is None or provider.command_policy is None:
            raise HTTPException(status_code=409, detail="configured laptop command policy is unavailable")
        if provider.command_policy.evaluate(command, args, working_directory=target.absolute).refused:
            raise HTTPException(status_code=422, detail="command refused by configured laptop allowlist")
        definition.update({"name":name.strip(),"command":command.strip(),"working_directory":relative,
                           "expected_sha256":expected_sha.lower()})
        try:
            updated = project_goal_store.update_task(task_id, expected_revision=current["revision"],
                definition=definition, actor_id="voiceos-local")
        except sqlite3.IntegrityError as exc:
            raise HTTPException(status_code=409, detail="task name already exists for this project") from exc
        if updated is None:
            raise HTTPException(status_code=409, detail="task changed during edit; refresh before retrying")
        return updated

    @app.patch("/api/v1/projects/{project_id}/tasks/{task_id}/enabled")
    async def project_task_enabled(request: Request, project_id: str, task_id: str,
                                  payload: dict[str, Any]) -> dict[str, Any]:
        _projects_local(request)
        task = project_goal_store.get_task(task_id)
        if task is None or task["project_id"] != project_id:
            raise HTTPException(status_code=404, detail="task not found")
        if set(payload) != {"revision", "enabled"} or type(payload.get("revision")) is not int \
                or type(payload.get("enabled")) is not bool:
            raise HTTPException(status_code=422, detail="provide current revision and enabled boolean")
        updated = project_goal_store.set_task_enabled(task_id, enabled=payload["enabled"],
            expected_revision=payload["revision"], actor_id="voiceos-local")
        if updated is None:
            raise HTTPException(status_code=409, detail="task revision is stale")
        return updated

    @app.delete("/api/v1/projects/{project_id}/tasks/{task_id}")
    async def project_task_disable(request: Request, project_id: str, task_id: str) -> dict[str, Any]:
        _projects_local(request)
        task = project_goal_store.get_task(task_id)
        if task is None or task["project_id"] != project_id:
            raise HTTPException(status_code=404, detail="task not found")
        task = project_goal_store.get_task(task_id)
        if task is None:
            raise HTTPException(status_code=404, detail="task not found")
        updated = project_goal_store.set_task_enabled(task_id, enabled=False,
            expected_revision=task["revision"], actor_id="voiceos-local")
        if updated is None:
            raise HTTPException(status_code=409, detail="task revision changed; refresh before disabling")
        return updated

    @app.post("/api/v1/projects/{project_id}/tasks/{task_id}/run")
    async def project_task_run(request: Request, project_id: str, task_id: str) -> dict[str, Any]:
        _projects_local(request)
        project, task = project_goal_store.get_project(project_id), project_goal_store.get_task(task_id)
        if project is None or task is None or task["project_id"] != project_id:
            raise HTTPException(status_code=404, detail="project task not found")
        if not task["enabled"]:
            raise HTTPException(status_code=409, detail="task is disabled")
        provider = next((p for p in getattr(app.state.engine, "providers", ()) if isinstance(p, LaptopProvider)), None)
        if provider is None or provider.command_policy is None:
            raise HTTPException(status_code=409, detail="the configured laptop command policy is unavailable")
        if project["archived_at"] is not None:
            raise HTTPException(status_code=409, detail="project is archived")
        workspace = _parallel_workspace()
        try:
            resolved = workspace.resolve(task["working_directory"], must_exist=True)
            if not os.path.isdir(resolved.absolute):
                raise ValueError("working directory is not a directory")
        except Exception as exc:
            raise HTTPException(status_code=409, detail="registered working directory is no longer available inside the approved workspace") from exc
        decision = provider.command_policy.evaluate(task["command"], task["arguments"], working_directory=resolved.absolute)
        if decision.refused:
            raise HTTPException(status_code=409, detail="registered executable or arguments are no longer allowed by current policy")
        device_id = _voiceos_local_device_id()
        if not device_id:
            raise HTTPException(status_code=409, detail="laptop agent unavailable")
        probe = GoalState(contract=GoalContract(description=f"Run registered task {task['name'][:80]}"), device_id=device_id)
        started = datetime.now(UTC).isoformat()
        step = await continuum.run_action(probe,"device.terminal.execute",{
            "command":task["command"],"arguments":task["arguments"],"working_directory":task["working_directory"],
            "timeout_s":task["timeout_seconds"],"env":{},
        })
        exit_code = step.observed.get("exit_code") if isinstance(step.observed,dict) else None
        terminal = step.settled
        verified = step.state == "succeeded" and step.verified is True and exit_code == task["expected_exit_code"]
        output_events = app.state.engine.events.transient(step.execution_id) if step.execution_id else []
        context = continuum.context()
        actor_id = context.actor.id if context.actor is not None else ""
        output_available = any(
            event.event_type == OUTPUT_EVENT_TYPE and event.actor == actor_id
            for event in output_events
        )
        output_bytes = step.observed.get("output_bytes") if isinstance(step.observed, dict) else None
        output_truncated = step.observed.get("output_truncated", False) if isinstance(step.observed, dict) else False
        auth_state = "AWAITING_APPROVAL" if step.state == "awaiting_approval" else (
            "DENIED" if step.state == "denied" else "AUTHORIZED" if step.execution_id else "NOT_AUTHORIZED"
        )
        run = project_goal_store.record_task_run(task_id=task_id,project_id=project_id,execution_id=step.execution_id,
            state=step.state,exit_code=exit_code,stdout="",stderr="",output_digest="",
            truncated=output_truncated is True,
            verification="VERIFIED" if verified else "FAILED" if terminal and step.state == "succeeded" else "PENDING" if not terminal else "UNVERIFIED",started_at=started,
            finished_at=datetime.now(UTC).isoformat() if terminal else None,error=step.error,
            task_revision=task["revision"],actor_id=actor_id,authorization=auth_state,
            output_status="AVAILABLE_TRANSIENT" if output_available else
                "UNAVAILABLE_AFTER_RETENTION" if terminal and isinstance(output_bytes, int) and output_bytes > 0 else
                "NO_OUTPUT_CAPTURED" if terminal and output_bytes == 0 else "NOT_COMPLETED",
            verification_detail={"expected_exit_code":task["expected_exit_code"],"observed_exit_code":exit_code,
                                 "execution_verified":step.verified})
        return {"project_id":project_id,"task_id":task_id,"execution_id":step.execution_id,
                "state":step.state,"exit_code":exit_code,"verification":run["verification"],"run_id":run["run_id"],
                "authorization":auth_state,"output_status":run["output_status"],"error":step.error}

    @app.post("/voiceos/project-command")
    async def voiceos_project_command(request: Request, payload: dict[str, Any]) -> dict[str, Any]:
        """Resolve a small typed project command, then require explicit confirmation to run."""
        _projects_local(request)
        text = payload.get("text")
        if not isinstance(text, str) or not text.strip() or len(text) > 300:
            raise HTTPException(status_code=422, detail="text must be 1..300 characters")
        request_text = " ".join(text.casefold().strip().rstrip(".!? ").split())
        commands = {
            "run my configured tests": "test", "run configured tests": "test",
            "run my tests": "test", "run tests": "test", "test my project": "test",
            "build my project": "build", "build this project": "build", "build project": "build",
            "run lint": "lint", "lint my project": "lint", "run my lint task": "lint",
            "run type check": "type_check", "run type checking": "type_check",
        }
        category = commands.get(request_text)
        if category is None:
            raise HTTPException(status_code=422, detail="unsupported project command; use a listed typed command")
        project = project_goal_store.selected_project()
        if project is None:
            return {"state":"CONFIGURATION_REQUIRED","detail":"Select a registered project first."}
        project_id = str(project["project_id"])
        if payload.get("confirm") is not True:
            tasks = [task for task in project_goal_store.list_tasks(project_id) if task["category"] == category]
            enabled = [task for task in tasks if task["enabled"]]
            if not enabled:
                return {"state":"CONFIGURATION_REQUIRED","project_id":project_id,
                        "detail":f"No enabled {category.replace('_', ' ')} task is registered for {project['name']}."}
            if len(enabled) > 1:
                return {"state":"DISAMBIGUATION_REQUIRED","project_id":project_id,
                        "tasks":[{"task_id":task["task_id"],"name":task["name"],"revision":task["revision"]}
                                 for task in enabled],
                        "detail":"More than one task matches. Select one before running."}
            task = enabled[0]
            revision = project_goal_store.get_task_revision(task["task_id"], task["revision"])
            return {"state":"PREVIEW","project_id":project_id,"project_name":project["name"],
                    "task_id":task["task_id"],"task_name":task["name"],"task_revision":task["revision"],
                    "category":task["category"],"command":task["command"],"arguments":task["arguments"],
                    "working_directory":task["working_directory"],"timeout_seconds":task["timeout_seconds"],
                    "expected_exit_code":task["expected_exit_code"],"required_authority":"current ActionMesh policy and per-action approval",
                    "immutable_revision_available":revision is not None,
                    "detail":"Review this registered task. Confirming submits it through ActionMesh policy; this preview itself runs nothing."}

        task_id, revision = payload.get("task_id"), payload.get("task_revision")
        idempotency_key = payload.get("idempotency_key")
        if not isinstance(task_id, str) or type(revision) is not int:
            raise HTTPException(status_code=422, detail="confirm requires the previewed task_id and task_revision")
        if not isinstance(idempotency_key, str) or not 16 <= len(idempotency_key) <= 128:
            raise HTTPException(status_code=422, detail="confirm requires an idempotency_key")
        selected_task = project_goal_store.get_task(task_id)
        if selected_task is None or selected_task["project_id"] != project_id:
            raise HTTPException(status_code=404, detail="the selected project does not own this task")
        if selected_task["revision"] != revision or not selected_task["enabled"]:
            raise HTTPException(status_code=409, detail="task changed or was disabled after preview; preview it again")
        prior = project_goal_store.get_project_workflow_by_key(idempotency_key)
        if prior is not None:
            if prior["project_id"] != project_id or prior["task_id"] != task_id or prior["task_revision"] != revision:
                raise HTTPException(status_code=409, detail="idempotency key already belongs to another request")
            return {"workflow":prior,"replayed":True}
        try:
            workflow = project_goal_store.create_project_workflow(
                project_id=project_id, actor_id="voiceos-local", request=text,
                task_id=task_id, task_revision=revision, run_id="", execution_id="",
                idempotency_key=idempotency_key, state="READY", detail="Task preview confirmed; submitting to ActionMesh.",
            )
        except sqlite3.IntegrityError:
            prior = project_goal_store.get_project_workflow_by_key(idempotency_key)
            if prior is None:
                raise HTTPException(status_code=409, detail="workflow request conflicted; inspect project history") from None
            return {"workflow":prior,"replayed":True}
        try:
            result = await project_task_run(request, project_id, task_id)
        except HTTPException as exc:
            project_goal_store.update_project_workflow(workflow["workflow_id"], state="FAILED",
                detail=f"Task submission was refused: {exc.detail}")
            raise
        state = "AWAITING_APPROVAL" if result["state"] == "awaiting_approval" else (
            "COMPLETED" if result["state"] == "succeeded" and result["verification"] == "VERIFIED" else
            "FAILED" if result["state"] in {"denied", "failed"} or result["verification"] == "FAILED" else
            "VERIFYING" if result["state"] == "succeeded" else "UNKNOWN"
        )
        updated_workflow = project_goal_store.update_project_workflow(workflow["workflow_id"], state=state,
            detail=f"Task execution {result['state']}; verification {result['verification']}.",
            run_id=result["run_id"], execution_id=result["execution_id"] or "")
        if updated_workflow is None:
            raise HTTPException(status_code=500, detail="workflow record disappeared during task execution")
        return {"workflow":updated_workflow,"task_result":result,"replayed":False}

    @app.get("/voiceos/project-workflows/{workflow_id}")
    async def voiceos_project_workflow(request: Request, workflow_id: str) -> dict[str, Any]:
        _projects_local(request)
        workflow = project_goal_store.get_project_workflow(workflow_id)
        if workflow is None:
            raise HTTPException(status_code=404, detail="workflow not found")
        if workflow["run_id"]:
            run = project_goal_store.task_run(workflow["run_id"])
            if run is not None:
                record = app.state.engine.record(workflow["execution_id"])
                actual = record.state.value if record is not None else "unknown"
                state = workflow["state"]
                if actual in {"awaiting_approval", "pending_approval"}:
                    state = "AWAITING_APPROVAL"
                elif actual in {"cancelled", "canceled"}:
                    state = "CANCELLED"
                elif actual == "interrupted":
                    state = "INTERRUPTED"
                elif actual in {"failed", "denied"}:
                    state = "FAILED"
                elif actual in {"success", "succeeded"}:
                    state = "COMPLETED" if run["verification"] == "VERIFIED" else (
                        "FAILED" if run["verification"] == "FAILED" else "VERIFYING")
                elif actual == "unknown":
                    state = "UNKNOWN"
                workflow = project_goal_store.update_project_workflow(workflow_id, state=state,
                    detail=f"Reconciled from authoritative execution state {actual}; verification {run['verification']}.",
                    execution_id=workflow["execution_id"])
        return {"workflow":workflow}

    @app.get("/api/v1/projects/{project_id}/workflows")
    async def project_workflows_list(request: Request, project_id: str,
                                     limit: int = 50, offset: int = 0) -> dict[str, Any]:
        _projects_local(request)
        project = project_goal_store.get_project(project_id)
        if project is None:
            raise HTTPException(status_code=404, detail="project not found")
        if not 1 <= limit <= 100 or offset < 0:
            raise HTTPException(status_code=400, detail="limit must be 1..100 and offset non-negative")
        return {"workflows":project_goal_store.list_project_workflows(project_id, limit=limit, offset=offset),
                "limit":limit,"offset":offset}

    @app.get("/api/v1/projects/{project_id}/task-runs")
    async def project_task_runs(request: Request, project_id: str, limit: int = 50, offset: int = 0) -> dict[str, Any]:
        _projects_local(request)
        if not 1 <= limit <= 100 or offset < 0:
            raise HTTPException(status_code=422, detail="invalid pagination")
        if project_goal_store.get_project(project_id) is None:
            raise HTTPException(status_code=404, detail="project not found")
        runs = project_goal_store.list_task_runs(project_id, limit=limit, offset=offset)
        engine = app.state.engine
        for run in runs:
            record = engine.record(run["execution_id"])
            if record is None:
                continue
            actual = record.state.value
            state_map = {"success":"succeeded", "waiting_permission":"awaiting_approval", "failed":"failed",
                         "denied":"denied", "timeout":"failed", "partially_completed":"interrupted",
                         "cancelled":"cancelled", "interrupted":"interrupted", "executing":"running"}
            state = state_map.get(actual, run["state"])
            settled = state in {"succeeded", "failed", "denied", "cancelled", "interrupted", "succeeded_unverified"}
            exit_code = run.get("exit_code")
            execution_verified = False
            output_bytes: int | None = None
            output_truncated = False
            for node in record.results.values():
                safe_result = node.get("result") if isinstance(node, dict) else None
                if isinstance(safe_result, dict):
                    if exit_code is None and type(safe_result.get("exit_code")) is int:
                        exit_code = safe_result["exit_code"]
                    if type(safe_result.get("output_bytes")) is int:
                        output_bytes = safe_result["output_bytes"]
                    output_truncated = output_truncated or safe_result.get("output_truncated") is True
                if isinstance(node, dict) and node.get("verified") is True:
                    execution_verified = True
            revision_record = project_goal_store.get_task_revision(run["task_id"], run["task_revision"])
            task_definition = revision_record["definition"] if revision_record else None
            expected = task_definition["expected_exit_code"] if task_definition else None
            prior_verification = run.get("verification_detail", {})
            prior_checks = prior_verification.get("checks") if isinstance(prior_verification, dict) else None
            if isinstance(prior_checks, dict):
                verification = run["verification"]
            elif state == "succeeded" and task_definition and (
                task_definition["artifact_path"] or task_definition["service_id"]
            ):
                # Exit status cannot establish an artifact or service condition. Keep
                # these runs explicitly unverified until the registered observer runs.
                verification = "UNVERIFIED" if settled else "PENDING"
            else:
                verification = "VERIFIED" if state == "succeeded" and exit_code == expected and execution_verified else (
                    "FAILED" if settled and state == "succeeded" and exit_code != expected else "UNVERIFIED" if settled else "PENDING")
            transient = engine.events.transient(run["execution_id"])
            has_output = any(event.event_type == OUTPUT_EVENT_TYPE and event.actor == run["actor_id"] for event in transient)
            output_status = run["output_status"]
            if output_bytes == 0:
                output_status = "NO_OUTPUT_CAPTURED"
            elif output_bytes is not None and output_bytes > 0:
                output_status = "AVAILABLE_TRANSIENT" if has_output else "UNAVAILABLE_AFTER_RETENTION"
            updated = project_goal_store.update_task_run(run["execution_id"], state=state, exit_code=exit_code,
                finished_at=run.get("finished_at") or (datetime.now(UTC).isoformat() if settled else None),
                error=record.error or run.get("error", ""),
                authorization="AUTHORIZED" if state not in {"awaiting_approval", "denied"} else state.upper(),
                verification=verification,
                verification_detail={**(prior_verification if isinstance(prior_verification,dict) else {}),
                                     "expected_exit_code":expected,"observed_exit_code":exit_code,
                                     "execution_verified":execution_verified,"authoritative_execution_state":actual,
                                     "output_bytes":output_bytes,"output_truncated":output_truncated},
                output_status=output_status,truncated=output_truncated)
            if updated:
                run.update(updated)
        return {"runs": runs}

    @app.get("/api/v1/projects/{project_id}/task-runs/{run_id}/output")
    async def project_task_run_output(request: Request, project_id: str, run_id: str) -> dict[str, Any]:
        _projects_local(request)
        run = project_goal_store.task_run(run_id)
        if run is None or run["project_id"] != project_id:
            raise HTTPException(status_code=404, detail="task run not found")
        context = continuum.context()
        actor_id = context.actor.id if context.actor is not None else ""
        if not actor_id or actor_id != run["actor_id"]:
            raise HTTPException(status_code=403, detail="task output belongs to a different operator")
        revision_record = project_goal_store.get_task_revision(run["task_id"], run["task_revision"])
        task_definition = revision_record["definition"] if revision_record else None
        capture_limit = min(65536, task_definition["output_limit"]) if task_definition else 65536
        events = app.state.engine.events.transient(run["execution_id"])
        chunks: dict[str, list[str]] = {"stdout": [], "stderr": []}
        total = 0
        truncated = False
        for event in events:
            if event.event_type != OUTPUT_EVENT_TYPE or event.actor != actor_id:
                continue
            stream = event.payload.get("stream")
            chunk = event.payload.get("chunk")
            if stream not in chunks or not isinstance(chunk, str):
                continue
            remaining = capture_limit - total
            if remaining <= 0:
                truncated = True
                break
            encoded = chunk.encode("utf-8")
            if len(encoded) > remaining:
                chunk = encoded[:remaining].decode("utf-8", errors="ignore")
                truncated = True
            chunks[stream].append(chunk)
            total += len(chunk.encode("utf-8"))
            truncated = truncated or bool(event.payload.get("truncated"))
        if not events and run["output_status"] == "NO_OUTPUT_CAPTURED":
            status = "NO_OUTPUT"
        elif not events:
            status = "UNAVAILABLE_AFTER_RESTART_OR_RETENTION"
        else:
            status = "AVAILABLE_TRANSIENT"
        stdout, stderr = "".join(chunks["stdout"]), "".join(chunks["stderr"])
        digest = hashlib.sha256((stdout + "\0" + stderr).encode("utf-8")).hexdigest() if events else ""
        if events:
            project_goal_store.update_task_run(run["execution_id"], state=run["state"], exit_code=run["exit_code"],
                finished_at=run["finished_at"], error=run["error"], authorization=run["authorization"],
                verification=run["verification"], verification_detail=run["verification_detail"],
                output_digest=digest, output_status=status, truncated=truncated)
        return {"run_id":run_id,"execution_id":run["execution_id"],"status":status,
                "stdout":stdout,"stderr":stderr,"digest":digest,"truncated":truncated}

    @app.post("/api/v1/projects/{project_id}/task-runs/{run_id}/verify")
    async def project_task_run_verify(request: Request, project_id: str, run_id: str) -> dict[str, Any]:
        _projects_local(request)
        run = project_goal_store.task_run(run_id)
        if run is None or run["project_id"] != project_id:
            raise HTTPException(status_code=404, detail="task run not found")
        revision_record = project_goal_store.get_task_revision(run["task_id"], run["task_revision"])
        task = revision_record["definition"] if revision_record else None
        if task is None:
            raise HTTPException(status_code=409, detail="immutable task revision is unavailable")
        record = app.state.engine.record(run["execution_id"])
        if record is None or record.state.value not in {"success", "failed", "cancelled", "interrupted"}:
            raise HTTPException(status_code=409, detail="task execution is not in a verifiable terminal state")
        execution_verified = any(
            isinstance(node, dict) and node.get("verified") is True for node in record.results.values()
        )
        details: dict[str, Any] = {"expected_exit_code":task["expected_exit_code"],
                                   "observed_exit_code":run["exit_code"],"execution_verified":execution_verified,
                                   "artifact_path":task["artifact_path"],"service_id":task["service_id"]}
        check_results: dict[str, bool | None] = {
            "exit_code": run["exit_code"] == task["expected_exit_code"] if execution_verified and run["exit_code"] is not None else None,
        }
        verification_execution = ""
        verification_unavailable = False
        if task["artifact_path"]:
            project = project_goal_store.get_project(project_id)
            if project is None or project["archived_at"] is not None:
                raise HTTPException(status_code=404, detail="project not found")
            target = "/".join(part for part in (project["root"], task["artifact_path"]) if part and part != ".")
            device_id = _voiceos_local_device_id()
            if not device_id:
                raise HTTPException(status_code=409, detail="laptop agent unavailable")
            observer = GoalState(contract=GoalContract(description=f"Verify task artifact {task['name'][:80]}"), device_id=device_id)
            hash_expected = task["expected_sha256"]
            observed = await continuum.run_action(observer,
                "device.files.hash" if hash_expected else "device.files.info", {"path":target})
            verification_execution = observed.execution_id
            exists = observed.observed.get("exists") if isinstance(observed.observed, dict) else None
            actual_hash = observed.observed.get("sha256") if isinstance(observed.observed, dict) else None
            check_results["artifact"] = (
                (actual_hash == hash_expected if hash_expected else exists is True)
                if observed.verified is True else None
            )
            details.update({"artifact_exists":exists,"expected_sha256":hash_expected,
                            "observed_sha256":actual_hash,"artifact_observation_verified":observed.verified,
                            "artifact_observation_execution_id":verification_execution})
        if task["service_id"]:
            service = project_goal_store.get_service(task["service_id"])
            if service is None or service["project_id"] != project_id:
                raise HTTPException(status_code=409, detail="registered verification service is no longer available to this project")
            device_id = _voiceos_local_device_id()
            if not device_id:
                raise HTTPException(status_code=409, detail="laptop agent unavailable for service verification")
            observer = GoalState(contract=GoalContract(description=f"Verify service health for {task['name'][:80]}"), device_id=device_id)
            observed = await continuum.run_action(observer, "device.server.status", {
                "name":service["name"], "health_path":service["health_path"],
                "expected_status":service["expected_status"], "service_id":service["service_id"],
            })
            verification_execution = observed.execution_id
            observed_at = datetime.now(UTC).isoformat()
            entries = observed.observed.get("servers", []) if isinstance(observed.observed, dict) else []
            entry = next((row for row in entries if isinstance(row, dict) and row.get("label") == service["name"]), None)
            healthy = entry.get("http_healthy") if entry else None
            process_state = entry.get("process_state", entry.get("state", "unknown")) if entry else "unknown"
            process_id = entry.get("process_id", "") if entry else ""
            process_pid = entry.get("pid") if entry else None
            identity_verified = (
                observed.verified is True and process_state == "running"
                and isinstance(process_id, str) and bool(process_id)
                and isinstance(process_pid, int) and not isinstance(process_pid, bool)
            )
            if identity_verified:
                check_results["process_running"] = True
            elif process_state in {"stopped", "exited", "terminated"} and process_id:
                check_results["process_running"] = False
            else:
                check_results["process_running"] = None
            http_state = entry.get("http_state", "UNKNOWN") if entry else "UNKNOWN"
            if observed.state in {"denied", "failed", "interrupted", "cancelled"} or not observed.verified or http_state in {"TIMEOUT", "UNKNOWN"}:
                check_results["service_health"] = None
                verification_unavailable = verification_unavailable or observed.state in {"denied", "failed", "interrupted", "cancelled"} or http_state == "TIMEOUT"
            else:
                check_results["service_health"] = healthy is True if healthy is not None else None
            details.update({"service_id":service["service_id"],"service_expected_status":service["expected_status"],
                "service_observed_status":entry.get("http_status") if entry else None,
                "service_health":healthy,"service_observer_verified":observed.verified,
                "service_observed_at":observed_at,"service_process_observed_at":observed_at,
                "service_execution_id":verification_execution,"service_state":http_state,
                "service_process_state":process_state,"service_process_id":process_id,
                "service_process_pid":process_pid,"service_process_identity_verified":identity_verified,
                "service_http_error":entry.get("http_error") if entry else "service_not_registered",
                "service_http_elapsed_ms":entry.get("http_elapsed_ms") if entry else None,
                "service_observer_execution_state":observed.state})
        failed = record.state.value != "success"
        contradicted = any(value is False for value in check_results.values())
        insufficient = any(value is None for value in check_results.values())
        verdict = "FAILED" if failed else "CONTRADICTED" if contradicted else (
            "UNAVAILABLE" if verification_unavailable else
            "INSUFFICIENT_EVIDENCE" if insufficient else "VERIFIED"
        )
        details["checks"] = check_results
        updated = project_goal_store.update_task_run(run["execution_id"], state=run["state"], exit_code=run["exit_code"],
            finished_at=run["finished_at"], error=run["error"], authorization=run["authorization"],
            verification=verdict, verification_detail=details)
        collected_at = datetime.now(UTC)
        source_refs = [run["execution_id"]]
        provenance_sources = [{"type":"actionmesh.execution", "identity":"ExecutionEngine", "reference":run["execution_id"]}]
        if details.get("artifact_observation_execution_id"):
            source_refs.append(details["artifact_observation_execution_id"])
            provenance_sources.append({"type":"filesystem.sha256" if task["expected_sha256"] else "filesystem.metadata",
                "identity":"device.files.hash" if task["expected_sha256"] else "device.files.info",
                "reference":details["artifact_observation_execution_id"],"independent_from":"ActionMesh execution"})
        if details.get("service_execution_id"):
            source_refs.append(details["service_execution_id"])
            provenance_sources.append({"type":"http.readiness", "identity":"device.server.status",
                "reference":details["service_execution_id"],"shares_adapter":"managed-service observer"})
            provenance_sources.append({"type":"os.process", "identity":"device.server.status managed-process registry",
                "reference":details["service_execution_id"],"shares_adapter":"same execution and provider as HTTP readiness"})
        correlation_id = request.headers.get("x-correlation-id", "")[:120] or uuid.uuid4().hex
        observed_at = details.get("service_observed_at") or collected_at.isoformat()
        evidence = project_goal_store.record_verification_evidence(
            project_id=project_id, task_id=run["task_id"], run_id=run_id, workflow_id="",
            execution_id=run["execution_id"], actor_id=run["actor_id"],
            observer_type="project-task-verifier", observer_identity="ActionMesh registered verification adapters",
            observed_at=observed_at, collected_at=collected_at.isoformat(),
            fresh_until=(collected_at + timedelta(seconds=60)).isoformat(),
            expected={"task_revision":run["task_revision"], "exit_code":task["expected_exit_code"],
                "artifact_path":task["artifact_path"], "sha256":task["expected_sha256"], "service_id":task["service_id"]},
            observed={"execution_state":record.state.value, "exit_code":run["exit_code"], "checks":check_results,
                "artifact_exists":details.get("artifact_exists"), "expected_sha256":details.get("expected_sha256"),
                "observed_sha256":details.get("observed_sha256"), "service_health":details.get("service_health"),
                "service_http_status":details.get("service_observed_status")},
            verdict=verdict, source_ref=",".join(source_refs), error_category="" if verdict in {"VERIFIED","CONTRADICTED"} else verdict,
            content_digest=hashlib.sha256(json.dumps(details,sort_keys=True).encode("utf-8")).hexdigest(),
            provenance={"sources":provenance_sources,"same_source_groups":["service process and HTTP readings share managed-service observer"]
                if details.get("service_id") else [], "raw_content_stored":False}, correlation_id=correlation_id,
        )
        return {"run":updated,"verification_execution_id":verification_execution,"verdict":verdict,
                "evidence":details,"proof_evidence":evidence}

    @app.get("/api/v1/projects/{project_id}/task-runs/{run_id}/evidence")
    async def project_task_run_evidence(
        request: Request, project_id: str, run_id: str, limit: int = 50, offset: int = 0,
        verdict: str | None = None, observer_type: str | None = None,
        since: str | None = None, until: str | None = None,
    ) -> dict[str, Any]:
        _projects_local(request)
        run = project_goal_store.task_run(run_id)
        if run is None or run["project_id"] != project_id:
            raise HTTPException(status_code=404, detail="task run not found")
        context = continuum.context()
        actor_id = context.actor.id if context.actor is not None else ""
        if actor_id != run["actor_id"]:
            raise HTTPException(status_code=403, detail="verification evidence belongs to a different operator")
        if not 1 <= limit <= 100 or offset < 0:
            raise HTTPException(status_code=422, detail="limit must be 1..100 and offset nonnegative")
        allowed_verdicts = {"VERIFIED", "CONTRADICTED", "FAILED", "INSUFFICIENT_EVIDENCE", "STALE", "UNAVAILABLE", "UNKNOWN"}
        if verdict is not None and verdict not in allowed_verdicts:
            raise HTTPException(status_code=422, detail="unsupported evidence verdict")
        if since and until and since > until:
            raise HTTPException(status_code=422, detail="since must not be later than until")
        evidence = project_goal_store.list_verification_evidence(
            project_id, run_id=run_id, verdict=verdict or "", observer_type=observer_type or "",
            since=since or "", until=until or "", limit=limit, offset=offset,
        )
        return {"evidence":evidence,"project_id":project_id,"run_id":run_id,
                "count":len(evidence),"limit":limit,"offset":offset}

    @app.post("/api/v1/projects/{project_id}/files/hash")
    async def projects_file_hash(
        request: Request, project_id: str, payload: dict[str, Any],
    ) -> dict[str, Any]:
        """Capture an operator-requested baseline via the normal file.read policy path."""
        _projects_local(request)
        if set(payload) != {"path"} or not isinstance(payload.get("path"), str):
            raise HTTPException(status_code=422, detail="provide one project-relative path")
        project = project_goal_store.get_project(project_id)
        if project is None or project["archived_at"] is not None:
            raise HTTPException(status_code=404, detail="project not found")
        relative_path = payload["path"].strip()
        if not relative_path:
            raise HTTPException(status_code=422, detail="path must be a non-empty project-relative file")
        workspace = _parallel_workspace()
        try:
            target = workspace.resolve(
                "/".join(part for part in (project["root"], relative_path) if part),
                must_exist=True,
            )
        except Exception as exc:
            raise HTTPException(status_code=422, detail="file target is unavailable or escapes the project") from exc
        device_id = _voiceos_local_device_id()
        if not device_id:
            raise HTTPException(status_code=409, detail="the laptop agent is unavailable")
        probe = GoalState(
            contract=GoalContract(description=f"Capture SHA-256 baseline for {target.relative}"),
            device_id=device_id,
        )
        step = await continuum.run_action(probe, "device.files.hash", {"path": target.relative})
        digest = step.observed.get("sha256") if isinstance(step.observed, dict) else None
        size = step.observed.get("size") if isinstance(step.observed, dict) else None
        if step.verified is not True or not isinstance(digest, str) or re.fullmatch(r"[a-f0-9]{64}", digest) is None:
            raise HTTPException(
                status_code=409,
                detail=step.error or "hash evidence is unavailable; check file.read permission and retry",
            )
        return {
            "project_id": project_id, "path": target.relative, "sha256": digest,
            "size": size, "execution_id": step.execution_id, "verified": True,
        }

    @app.post("/api/v1/projects/{project_id}/open")
    async def projects_open(
        request: Request, project_id: str, payload: dict[str, Any],
    ) -> dict[str, Any]:
        _projects_local(request)
        if set(payload) != {"ide"} or not isinstance(payload.get("ide"), str):
            raise HTTPException(status_code=422, detail="provide one supported ide name")
        project = project_goal_store.get_project(project_id)
        if project is None or project["archived_at"] is not None:
            raise HTTPException(status_code=404, detail="project not found")
        device_id = _voiceos_local_device_id()
        if not device_id:
            raise HTTPException(status_code=409, detail="the laptop agent is unavailable")
        probe = GoalState(
            contract=GoalContract(description=f"Open {project['name'][:80]}"), device_id=device_id,
        )
        step = await continuum.run_action(
            probe, "device.project.open", {"project": project["root"] or ".", "ide": payload["ide"]},
        )
        return {
            "project_id": project_id, "execution_id": step.execution_id,
            "state": step.state, "verified": step.verified, "error": step.error,
        }

    @app.post("/api/v1/projects/{project_id}/archive")
    async def projects_archive(request: Request, project_id: str) -> dict[str, Any]:
        _projects_local(request)
        project = project_goal_store.get_project(project_id)
        if project is None:
            raise HTTPException(status_code=404, detail="project not found")
        with project_goal_store.db:
            project_goal_store.db.execute(
                "UPDATE projects SET archived_at=?,updated_at=? WHERE project_id=?",
                (datetime.now(UTC).isoformat(), datetime.now(UTC).isoformat(), project_id),
            )
        return {"project_id": project_id, "state": "ARCHIVED"}

    @app.get("/api/v1/goals")
    async def goals_list(
        request: Request, project_id: str | None = None, limit: int = 50, offset: int = 0,
        include_archived: bool = False,
    ) -> dict[str, Any]:
        _projects_local(request)
        if not 1 <= limit <= 100 or offset < 0:
            raise HTTPException(status_code=422, detail="limit must be 1..100 and offset nonnegative")
        rows = project_goal_store.list_goals(
            project_id=project_id, limit=limit, offset=offset, include_archived=include_archived,
        )
        return {"goals": [_goal_view(row) for row in rows], "count": len(rows), "limit": limit, "offset": offset}

    def _is_verified_hash_capture(execution_id: str, path: str, digest: str) -> bool:
        record = engine.record(execution_id)
        if record is None or record.state.value != "success":
            return False
        return any(
            isinstance(node, dict)
            and node.get("action_type") == "device.files.hash"
            and node.get("state") == "success"
            and node.get("verified") is True
            and isinstance(node.get("result"), dict)
            and node["result"].get("path") == path
            and node["result"].get("sha256") == digest
            for node in record.results.values()
        )

    @app.post("/api/v1/goals")
    async def goals_create(request: Request, payload: dict[str, Any]) -> dict[str, Any]:
        _projects_local(request)
        allowed = {
            "project_id", "description", "contract_type", "resource", "expected",
            "interval_seconds", "attempt_budget", "monitoring_enabled", "recovery",
            "baseline_execution_id",
        }
        if "grants" in payload:
            raise HTTPException(status_code=400, detail="permission grants are server-side")
        if set(payload) - allowed or not allowed.intersection(payload):
            raise HTTPException(status_code=422, detail="invalid Goal Contract fields")
        project_id = payload.get("project_id") or (project_goal_store.selected_project() or {}).get("project_id")
        project = project_goal_store.get_project(project_id) if isinstance(project_id, str) else None
        if project is None or project["archived_at"] is not None:
            raise HTTPException(status_code=409, detail="select or register a project first")
        project_id = str(project["project_id"])
        device_id = _voiceos_local_device_id()
        if not device_id:
            raise HTTPException(status_code=409, detail="the laptop agent is unavailable")
        contract_type = payload.get("contract_type")
        resource = payload.get("resource", "")
        if contract_type not in {"file_exists", "file_sha256", "managed_process", "app_running", "git_clean", "http_service"}:
            raise HTTPException(status_code=422, detail="supported goal types: file_exists, file_sha256, managed_process, app_running, git_clean, http_service")
        if not isinstance(resource, str):
            raise HTTPException(status_code=422, detail="resource must be text")
        expected = payload.get("expected", True)
        if contract_type == "file_sha256":
            if not isinstance(expected, str) or re.fullmatch(r"[a-fA-F0-9]{64}", expected) is None:
                raise HTTPException(status_code=422, detail="file_sha256 expected must be a captured 64-character SHA-256 digest")
            expected_contract: dict[str, Any] = {"sha256": expected.lower()}
        elif contract_type == "managed_process":
            if not isinstance(expected, str) or expected not in {"running", "stopped", "exited_successfully", "failed", "uncertain"}:
                raise HTTPException(status_code=422, detail="managed_process expected must be running, stopped, exited_successfully, failed, or uncertain")
            expected_contract = {"condition": expected}
        else:
            if type(expected) is not bool:
                raise HTTPException(status_code=422, detail="expected must be boolean")
            expected_contract = {"value": expected}
        workspace = _parallel_workspace()
        if contract_type in {"file_exists", "file_sha256"}:
            if not resource.strip():
                raise HTTPException(status_code=422, detail=f"{contract_type} requires a project-relative file")
            combined = "/".join(part for part in (project["root"], resource.strip()) if part)
            try:
                resolved = workspace.resolve(combined, must_exist=False)
            except Exception as exc:
                raise HTTPException(status_code=422, detail="file target escapes the approved workspace") from exc
            resource_identity = resolved.relative
            observer = "workspace.file.sha256" if contract_type == "file_sha256" else "workspace.file.exists"
        elif contract_type == "app_running":
            try:
                app_contract = GoalContract(
                    description="Observe supported macOS application", invariant="app_running",
                    resource=resource, expected=expected,
                )
            except Exception as exc:
                raise HTTPException(status_code=422, detail="application is not in the supported allowlist") from exc
            resource_identity = app_contract.resource
            observer = "macos.application.running"
        elif contract_type == "git_clean":
            if not project["root"]:
                raise HTTPException(status_code=422, detail="register a repository below the workspace root")
            resource_identity = project["root"]
            observer = "git.working_tree.clean"
        elif contract_type == "managed_process":
            service = project_goal_store.get_service(resource)
            if service is None or service["project_id"] != project_id:
                raise HTTPException(status_code=422, detail="resource must identify a managed process in this project")
            resource_identity = service["service_id"]
            observer = "actionmesh.managed_process.lifecycle"
        else:
            service = project_goal_store.get_service(resource)
            if service is None or service["project_id"] != project_id:
                raise HTTPException(status_code=422, detail="resource must identify a managed service in this project")
            resource_identity = service["service_id"]
            observer = "loopback.http.status"
        baseline_execution_id = payload.get("baseline_execution_id", "")
        if contract_type == "file_sha256":
            if not isinstance(baseline_execution_id, str) or not baseline_execution_id:
                raise HTTPException(status_code=422, detail="capture a file baseline through ActionMesh before creating this goal")
            if not _is_verified_hash_capture(
                baseline_execution_id, resource_identity, expected_contract["sha256"],
            ):
                raise HTTPException(status_code=409, detail="baseline execution does not prove this file hash")
        elif baseline_execution_id:
            raise HTTPException(status_code=422, detail="baseline_execution_id is only valid for file_sha256 goals")
        interval = payload.get("interval_seconds", 60)
        budget = payload.get("attempt_budget", 0)
        monitoring_enabled = payload.get("monitoring_enabled", False)
        if type(interval) is not int or not 3 <= interval <= 3600:
            raise HTTPException(status_code=422, detail="interval_seconds must be 3..3600")
        if type(budget) is not int or not 0 <= budget <= 10:
            raise HTTPException(status_code=422, detail="attempt_budget must be 0..10")
        if type(monitoring_enabled) is not bool:
            raise HTTPException(status_code=422, detail="monitoring_enabled must be boolean")
        recovery_payload = payload.get("recovery", {"enabled": False})
        if not isinstance(recovery_payload, dict) or set(recovery_payload) - {"enabled"} \
            or type(recovery_payload.get("enabled", False)) is not bool:
            raise HTTPException(status_code=422, detail="recovery may only contain an enabled boolean")
        recovery_enabled = bool(recovery_payload.get("enabled", False))
        if recovery_enabled and (contract_type != "http_service" or not 1 <= budget <= 3):
            raise HTTPException(status_code=422, detail="manual restart recovery requires an HTTP service and attempt_budget 1..3")
        if not recovery_enabled and budget:
            raise HTTPException(status_code=422, detail="attempt_budget requires enabled manual recovery")
        description = str(payload.get("description") or f"{contract_type}: {resource_identity}")[:120]
        result = project_goal_store.create_goal(
            project_id=project_id, owner_id="voiceos-local", device_id=device_id,
            description=description,
            resource_identity=resource_identity, contract_type=contract_type,
            expected=expected_contract, observer=observer, interval_seconds=interval,
            recovery={"enabled": recovery_enabled, "mode": "manual_approval" if recovery_enabled else "observe_only"}, attempt_budget=budget,
            monitoring_enabled=monitoring_enabled,
            baseline_execution_id=baseline_execution_id,
        )
        return _goal_view(result)

    @app.get("/api/v1/goals/{goal_id}")
    async def goals_get(request: Request, goal_id: str) -> dict[str, Any]:
        _projects_local(request)
        goal = project_goal_store.get_goal(goal_id)
        if goal is None:
            raise HTTPException(status_code=404, detail="goal not found")
        return _goal_view(goal)

    @app.patch("/api/v1/goals/{goal_id}")
    async def goals_update(request: Request, goal_id: str, payload: dict[str, Any]) -> dict[str, Any]:
        _projects_local(request)
        allowed = {"description", "resource", "expected", "interval_seconds", "monitoring_enabled", "baseline_execution_id"}
        if "grants" in payload:
            raise HTTPException(status_code=400, detail="permission grants are server-side")
        if not payload or set(payload) - allowed:
            raise HTTPException(status_code=422, detail="invalid Goal Contract update fields")
        current = project_goal_store.get_goal(goal_id)
        if current is None or current["archived_at"] is not None:
            raise HTTPException(status_code=404, detail="goal not found")
        expected: dict[str, Any] | None = None
        if "expected" in payload:
            if current["contract_type"] == "managed_process":
                if not isinstance(payload["expected"], str) or payload["expected"] not in {"running", "stopped", "exited_successfully", "failed", "uncertain"}:
                    raise HTTPException(status_code=422, detail="expected must be a supported managed process condition")
                expected = {"condition": payload["expected"]}
            elif current["contract_type"] == "file_sha256":
                if not isinstance(payload["expected"], str) or re.fullmatch(r"[a-fA-F0-9]{64}", payload["expected"]) is None:
                    raise HTTPException(status_code=422, detail="expected must be a 64-character SHA-256 digest")
                expected = {"sha256": payload["expected"].lower()}
            else:
                if type(payload["expected"]) is not bool:
                    raise HTTPException(status_code=422, detail="expected must be boolean")
                expected = {"value": payload["expected"]}
        interval = payload.get("interval_seconds")
        if interval is not None and (type(interval) is not int or not 3 <= interval <= 3600):
            raise HTTPException(status_code=422, detail="interval_seconds must be 3..3600")
        monitoring = payload.get("monitoring_enabled")
        if monitoring is not None and type(monitoring) is not bool:
            raise HTTPException(status_code=422, detail="monitoring_enabled must be boolean")
        resource_identity: str | None = None
        if "resource" in payload:
            resource = payload["resource"]
            if not isinstance(resource, str):
                raise HTTPException(status_code=422, detail="resource must be text")
            if current["contract_type"] in {"file_exists", "file_sha256"}:
                project = project_goal_store.get_project(current["project_id"])
                if project is None or not resource.strip():
                    raise HTTPException(status_code=422, detail="file resource is required")
                combined = "/".join(part for part in (project["root"], resource.strip()) if part)
                try:
                    resource_identity = _parallel_workspace().resolve(
                        combined, must_exist=False,
                    ).relative
                except Exception as exc:
                    raise HTTPException(status_code=422, detail="file target escapes the approved workspace") from exc
            elif current["contract_type"] == "app_running":
                try:
                    resource_identity = GoalContract(
                        description="Validate supported application", invariant="app_running",
                        resource=resource, expected=True,
                    ).resource
                except Exception as exc:
                    raise HTTPException(status_code=422, detail="application is not in the supported allowlist") from exc
            elif current["contract_type"] in {"http_service", "managed_process"}:
                service = project_goal_store.get_service(resource)
                if service is None or service["project_id"] != current["project_id"]:
                    raise HTTPException(status_code=422, detail="resource must identify a managed service/process in this project")
                resource_identity = service["service_id"]
            else:
                raise HTTPException(status_code=422, detail="git_clean goals do not have a resource field")
        baseline_execution_id = payload.get("baseline_execution_id", "")
        if baseline_execution_id and current["contract_type"] != "file_sha256":
            raise HTTPException(status_code=422, detail="baseline_execution_id is only valid for file_sha256 goals")
        if current["contract_type"] == "file_sha256" and expected is not None:
            target_path = resource_identity or current["resource_identity"]
            digest = expected.get("sha256")
            if not isinstance(digest, str):
                raise HTTPException(status_code=422, detail="a SHA-256 digest is required")
            needs_capture = digest != current["expected"].get("sha256") or bool(baseline_execution_id)
            if needs_capture and (
                not isinstance(baseline_execution_id, str)
                or not _is_verified_hash_capture(baseline_execution_id, target_path, digest)
            ):
                raise HTTPException(status_code=409, detail="new file baseline must be captured and verified through ActionMesh")
        elif baseline_execution_id:
            raise HTTPException(status_code=422, detail="baseline capture requires a SHA-256 goal update")
        description = payload.get("description")
        if description is not None and (not isinstance(description, str) or not description.strip()):
            raise HTTPException(status_code=422, detail="description must be non-empty text")
        updated = project_goal_store.update_goal(
            goal_id, description=description.strip() if isinstance(description, str) else None,
            resource_identity=resource_identity, expected=expected, interval_seconds=interval,
            monitoring_enabled=monitoring,
            baseline_execution_id=baseline_execution_id,
        )
        if updated is None:
            raise HTTPException(status_code=404, detail="goal not found")
        return updated

    @app.post("/api/v1/goals/{goal_id}/observe")
    async def goals_observe(request: Request, goal_id: str) -> dict[str, Any]:
        _projects_local(request)
        return await _observe_goal(goal_id)

    def _reconcile_goal_recoveries(goal_id: str) -> list[dict[str, Any]]:
        attempts = project_goal_store.list_repairs(goal_id)
        for attempt in attempts:
            execution_id = attempt.get("execution_id")
            if execution_id and attempt["status"] in {"PENDING_APPROVAL", "EXECUTING"}:
                record = app.state.engine.record(execution_id)
                if record is None:
                    project_goal_store.finish_repair(
                        attempt["attempt_id"], status="INTERRUPTED", execution_id=execution_id,
                        detail="Execution record is unavailable; inspect before retrying.",
                    )
                elif record.state.value in {"success", "failed", "cancelled", "denied", "timeout", "interrupted", "partially_completed"}:
                    project_goal_store.finish_repair(
                        attempt["attempt_id"], status=record.state.value.upper(),
                        execution_id=execution_id, detail=f"ActionMesh execution ended: {record.state.value}",
                    )
        return project_goal_store.list_repairs(goal_id)

    def _reconcile_service_controls(goal_id: str | None = None) -> None:
        terminal_states = {
            "success", "failed", "cancelled", "denied", "timeout", "interrupted",
            "partially_completed",
        }
        for execution_id in project_goal_store.pending_service_executions(goal_id):
            record = engine.record(execution_id)
            if record is None or record.state.value not in terminal_states:
                continue
            project_goal_store.reconcile_service_execution(
                execution_id, terminal_state=record.state.value,
                detail=f"Managed service action reconciled from ActionMesh execution: {record.state.value}",
            )

    @app.get("/api/v1/goals/{goal_id}/recoveries")
    async def goals_recoveries(request: Request, goal_id: str) -> dict[str, Any]:
        _projects_local(request)
        goal = project_goal_store.get_goal(goal_id)
        if goal is None:
            raise HTTPException(status_code=404, detail="goal not found")
        return {"attempts": _reconcile_goal_recoveries(goal_id)}

    @app.post("/api/v1/goals/{goal_id}/recover")
    async def goals_recover(request: Request, goal_id: str) -> dict[str, Any]:
        _projects_local(request)
        goal = project_goal_store.get_goal(goal_id)
        if goal is None or goal["archived_at"] is not None:
            raise HTTPException(status_code=404, detail="goal not found")
        if (goal["contract_type"] != "http_service" or not goal["recovery"].get("enabled")
            or goal["recovery"].get("mode") != "manual_approval"):
            raise HTTPException(status_code=409, detail="this goal has no registered manual recovery capability")
        fresh = await _observe_goal(goal_id)
        if fresh["verdict"] != "VIOLATED":
            raise HTTPException(status_code=409, detail="fresh observation did not confirm a service violation")
        _reconcile_goal_recoveries(goal_id)
        service = project_goal_store.get_service(goal["resource_identity"])
        if service is None or service["project_id"] != goal["project_id"]:
            raise HTTPException(status_code=409, detail="registered service configuration is unavailable")
        attempt = project_goal_store.begin_repair(
            goal_id, service["service_id"], budget=int(goal["attempt_budget"]),
        )
        if attempt is None:
            raise HTTPException(status_code=409, detail="recovery attempt budget is exhausted")
        if not attempt["created"]:
            return {"attempt": attempt, "state": "already_pending", "execution_id": attempt["execution_id"]}
        device_id = _voiceos_local_device_id()
        if not device_id or device_id != goal["device_id"]:
            project_goal_store.finish_repair(
                attempt["attempt_id"], status="REFUSED", detail="goal's registered device is unavailable",
            )
            raise HTTPException(status_code=409, detail="goal's registered device is unavailable")
        try:
            workspace = _parallel_workspace()
            relative_workdir = service["working_directory"]
            resolved = workspace.resolve(relative_workdir or ".", must_exist=True)
            if not os.path.isdir(resolved.absolute):
                raise ValueError("working directory is not a directory")
        except Exception as exc:
            project_goal_store.finish_repair(
                attempt["attempt_id"], status="REFUSED", detail="service working directory is unavailable",
            )
            raise HTTPException(status_code=409, detail="service working directory is unavailable") from exc
        probe = GoalState(
            contract=GoalContract(description=f"Restart registered service {service['name']}"),
            device_id=device_id,
        )
        def recovery_checkpoint(session: TaskSession) -> None:
            current = session.steps[0]
            status = {
                "awaiting_approval": "PENDING_APPROVAL", "running": "EXECUTING",
                "succeeded": "SUCCEEDED", "failed": "FAILED", "denied": "REFUSED",
            }.get(current.state, current.state.upper())
            project_goal_store.record_repair_dispatch(
                attempt["attempt_id"], status=status, execution_id=current.execution_id,
            )

        step = await continuum.run_action(probe, "device.server.start", {
            "name": service["name"], "command": service["command"],
            "arguments": service["arguments"], "working_directory": relative_workdir,
            "port": service["port"],
        }, on_checkpoint=recovery_checkpoint, idempotency_key=attempt["idempotency_key"])
        state = {
            "awaiting_approval": "PENDING_APPROVAL", "running": "EXECUTING",
            "succeeded": "SUCCEEDED", "failed": "FAILED", "denied": "REFUSED",
        }.get(step.state, step.state.upper())
        project_goal_store.finish_repair(
            attempt["attempt_id"], status=state, execution_id=step.execution_id,
            detail=step.error or f"ActionMesh recovery request: {step.state}",
        )
        return {"attempt": project_goal_store.list_repairs(goal_id)[0], "state": step.state,
                "execution_id": step.execution_id, "verified": step.verified, "error": step.error}

    async def _observe_goal(goal_id: str) -> dict[str, Any]:
        goal = project_goal_store.get_goal(goal_id)
        if goal is None or goal["archived_at"] is not None:
            raise HTTPException(status_code=404, detail="goal not found")
        if goal["state"] != "ACTIVE":
            raise HTTPException(status_code=409, detail="resume this goal before observing")
        project = project_goal_store.get_project(goal["project_id"])
        if project is None:
            raise HTTPException(status_code=409, detail="registered project is unavailable")
        device_id = _voiceos_local_device_id()
        if not device_id or device_id != goal["device_id"]:
            raise HTTPException(status_code=409, detail="goal's registered device is unavailable")
        service_info: dict[str, Any] = {}
        row: dict[str, Any] | None = None
        if goal["contract_type"] in {"file_exists", "file_sha256"}:
            action_type, parameters, field = "device.files.info", {"path": goal["resource_identity"]}, "exists"
            if goal["contract_type"] == "file_sha256":
                action_type, parameters, field = "device.files.hash", {"path": goal["resource_identity"]}, "sha256"
        elif goal["contract_type"] == "app_running":
            action_type, parameters, field = "device.app.status_native", {"app": goal["resource_identity"]}, "running"
        elif goal["contract_type"] in {"http_service", "managed_process"}:
            service = project_goal_store.get_service(goal["resource_identity"])
            if service is None or service["project_id"] != goal["project_id"]:
                raise HTTPException(status_code=409, detail="registered service/process configuration is unavailable")
            service_info = service
            action_type = "device.server.status"
            if goal["contract_type"] == "http_service":
                parameters = {
                    "name": service_info["name"], "health_path": service_info["health_path"],
                    "expected_status": service_info["expected_status"],
                    "service_id": service_info["service_id"],
                }
                field = "http_healthy"
            else:
                parameters = {"name": service_info["name"]}
                field = "process_state"
        else:
            action_type, parameters, field = "device.project.status", {"project": project["root"]}, "changed"
        probe = GoalState(
            contract=GoalContract(description=f"Observe {goal['contract_type']}"), device_id=device_id,
        )
        step = await continuum.run_action(probe, action_type, parameters)
        value: bool | str | None = None
        if step.verified is True:
            raw: Any
            if goal["contract_type"] in {"http_service", "managed_process"}:
                rows = step.observed.get("servers", [])
                row = next((item for item in rows if item.get("label") == service_info["name"]), None)
                # This goal is tied to a registered managed service. An empty result
                # from the agent's own server registry is an observable stopped state,
                # not an unknown service; a different process on the port is not proof
                # that this registered service is running.
                if goal["contract_type"] == "http_service":
                    raw = row.get("http_healthy") if isinstance(row, dict) else None
                else:
                    raw = None
                    if isinstance(row, dict):
                        process_state = row.get("state")
                        exit_code = row.get("exit_code")
                        if process_state == "running":
                            raw = "running"
                        elif process_state == "stopped":
                            raw = "stopped"
                        elif process_state in {"exited", "terminated"} and isinstance(exit_code, int):
                            raw = "exited_successfully" if exit_code == 0 else "failed"
                        else:
                            raw = "uncertain"
            else:
                raw = step.observed.get(field)
            if goal["contract_type"] == "git_clean" and type(raw) is int:
                value = raw == 0
            elif type(raw) is bool or (goal["contract_type"] == "managed_process" and isinstance(raw, str)):
                value = raw
        if goal["contract_type"] == "file_sha256":
            digest = step.observed.get("sha256") if step.verified is True else None
            if isinstance(digest, str) and re.fullmatch(r"[a-f0-9]{64}", digest):
                value = digest
            else:
                value = None
            expected_hash = goal["expected"].get("sha256")
            verdict = "UNKNOWN" if value is None else ("VERIFIED" if value == expected_hash else "VIOLATED")
            observed = {
                field: value, "size": step.observed.get("size") if step.verified is True else None,
                "execution_state": step.state,
            }
        elif goal["contract_type"] == "managed_process":
            expected_condition = goal["expected"].get("condition")
            verdict = "UNKNOWN" if value is None else ("VERIFIED" if value == expected_condition else "VIOLATED")
            observed = {
                "process_state": row.get("state") if isinstance(row, dict) else "unknown",
                "condition": value,
                "exit_code": row.get("exit_code") if isinstance(row, dict) else None,
                "pid": row.get("pid") if isinstance(row, dict) else None,
                "process_id": row.get("process_id") if isinstance(row, dict) else None,
                "execution_state": step.state,
            }
        else:
            expected_value = bool(goal["expected"].get("value"))
            verdict = "UNKNOWN" if value is None else ("VERIFIED" if value == expected_value else "VIOLATED")
            observed = {field: value, "execution_state": step.state}
        if goal["contract_type"] == "http_service":
            observed.update({
                "process_state": row.get("process_state", row.get("state", "unknown")) if isinstance(row, dict) else "unknown",
                "listening": row.get("listening") if isinstance(row, dict) else None,
                "http_status": row.get("http_status") if isinstance(row, dict) else None,
                "health_state": row.get("http_state") if isinstance(row, dict) else "UNKNOWN",
                "http_state": row.get("http_state") if isinstance(row, dict) else "UNKNOWN",
                "response_time_ms": row.get("http_elapsed_ms") if isinstance(row, dict) else None,
                "http_error": row.get("http_error") if isinstance(row, dict) else "service_not_registered",
                "service": service_info["name"],
                "observed_at": datetime.now(UTC).isoformat(),
            })
        if step.error:
            observed["error"] = step.error[:240]
        project_goal_store.record_observation(
            goal_id, observer=goal["observer"], target_identity=goal["resource_identity"],
            expected=goal["expected"], observed=observed, verdict=verdict,
            fresh_until=(datetime.now(UTC) + timedelta(seconds=goal["interval_seconds"])).isoformat(),
            execution_id=step.execution_id,
        )
        return {
            "goal_id": goal_id, "execution_id": step.execution_id,
            "state": step.state, "verified": step.verified, "verdict": verdict,
            "observed": observed,
        }

    @app.post("/api/v1/goals/{goal_id}/monitor")
    async def goals_monitor(request: Request, goal_id: str, payload: dict[str, Any]) -> dict[str, Any]:
        _projects_local(request)
        if set(payload) != {"enabled"} or type(payload["enabled"]) is not bool:
            raise HTTPException(status_code=422, detail="enabled must be a boolean")
        goal = project_goal_store.set_monitoring(goal_id, payload["enabled"])
        if goal is None:
            raise HTTPException(status_code=404, detail="goal not found")
        return goal

    async def _monitor_project_goals(stop: asyncio.Event) -> None:
        while not stop.is_set():
            now = datetime.now(UTC)
            for goal in project_goal_store.monitored_goals():
                last = goal.get("last_observed_at")
                due = True
                if last:
                    try:
                        due = (now - datetime.fromisoformat(last)).total_seconds() >= goal["interval_seconds"]
                    except (TypeError, ValueError):
                        due = True
                if not due:
                    continue
                try:
                    await _observe_goal(goal["goal_id"])
                except Exception as exc:
                    logging.getLogger(__name__).exception("Project goal observation failed")
                    fresh_until = (
                        datetime.now(UTC) + timedelta(seconds=goal["interval_seconds"])
                    ).isoformat()
                    project_goal_store.record_observation(
                        goal["goal_id"], observer=goal["observer"],
                        target_identity=goal["resource_identity"], expected=goal["expected"],
                        observed={"error": f"{type(exc).__name__}: {str(exc)[:180]}"},
                        verdict="UNKNOWN", fresh_until=fresh_until, execution_id="",
                    )
            with suppress(TimeoutError):
                await asyncio.wait_for(stop.wait(), timeout=1.0)

    app.state.project_goal_monitor = _monitor_project_goals

    @app.post("/api/v1/goals/{goal_id}/pause")
    async def goals_pause(request: Request, goal_id: str) -> dict[str, Any]:
        _projects_local(request)
        goal = project_goal_store.set_state(goal_id, "PAUSED")
        if goal is None:
            raise HTTPException(status_code=404, detail="goal not found")
        return goal

    @app.post("/api/v1/goals/{goal_id}/resume")
    async def goals_resume(request: Request, goal_id: str) -> dict[str, Any]:
        _projects_local(request)
        goal = project_goal_store.set_state(goal_id, "ACTIVE")
        if goal is None:
            raise HTTPException(status_code=404, detail="goal not found")
        return goal

    @app.post("/api/v1/goals/{goal_id}/archive")
    async def goals_archive(request: Request, goal_id: str) -> dict[str, Any]:
        _projects_local(request)
        goal = project_goal_store.archive_goal(goal_id)
        if goal is None:
            raise HTTPException(status_code=404, detail="goal not found")
        return goal

    @app.get("/api/v1/goals/{goal_id}/events")
    async def goals_events(
        request: Request, goal_id: str, limit: int = 50, offset: int = 0,
        event_type: str | None = None,
    ) -> dict[str, Any]:
        _projects_local(request)
        if project_goal_store.get_goal(goal_id) is None:
            raise HTTPException(status_code=404, detail="goal not found")
        if not 1 <= limit <= 100 or offset < 0:
            raise HTTPException(status_code=422, detail="limit must be 1..100 and offset nonnegative")
        _reconcile_goal_recoveries(goal_id)
        _reconcile_service_controls(goal_id)
        events = project_goal_store.list_events(goal_id, limit=limit, offset=offset, event_type=event_type)
        return {"events": events, "count": len(events), "limit": limit, "offset": offset}

    @app.get("/api/v1/events")
    async def project_goal_events(
        request: Request, project_id: str | None = None, limit: int = 50,
        offset: int = 0, event_type: str | None = None,
    ) -> dict[str, Any]:
        _projects_local(request)
        if not 1 <= limit <= 100 or offset < 0:
            raise HTTPException(status_code=422, detail="limit must be 1..100 and offset nonnegative")
        for goal in project_goal_store.list_goals(project_id=project_id, limit=100):
            _reconcile_goal_recoveries(goal["goal_id"])
            _reconcile_service_controls(goal["goal_id"])
        events = project_goal_store.list_events(
            None, project_id=project_id, limit=limit, offset=offset, event_type=event_type,
        )
        return {"events": events, "count": len(events), "limit": limit, "offset": offset}

    @app.get("/api/v1/goals/{goal_id}/evidence")
    async def goals_evidence(
        request: Request, goal_id: str, limit: int = 50, offset: int = 0,
    ) -> dict[str, Any]:
        _projects_local(request)
        if project_goal_store.get_goal(goal_id) is None:
            raise HTTPException(status_code=404, detail="goal not found")
        if not 1 <= limit <= 100 or offset < 0:
            raise HTTPException(status_code=422, detail="limit must be 1..100 and offset nonnegative")
        evidence = project_goal_store.list_observations(goal_id, limit=limit, offset=offset)
        return {"observations": evidence, "count": len(evidence), "limit": limit, "offset": offset}

    # -- ParallelWorld: preview is a registered read capability; apply is a
    # server-minted sequence of ordinary file actions through this same engine.
    def _parallel_workspace() -> Workspace:
        agent = getattr(app.state, "agent", None)
        root = getattr(getattr(agent, "config", None), "workspace_root", "")
        if not root:
            raise HTTPException(status_code=409, detail="Configure the laptop agent workspace first")
        try:
            return Workspace(root)
        except Exception as exc:
            raise HTTPException(status_code=409, detail="Configured workspace is unavailable") from exc

    def _parallel_local(request: Request) -> None:
        if not _is_local(request) or getattr(request.state, "credential", None) is not None:
            raise HTTPException(status_code=403, detail="ParallelWorld is available to the local operator only")

    def _parallel_workspace_identity(workspace: Workspace, project_id: object) -> str:
        """Bind a preview to the canonical workspace and registered project root."""
        workspace_root = os.path.realpath(workspace.root)
        project_root = ""
        if project_id is not None:
            if not isinstance(project_id, str) or not project_id:
                raise HTTPException(status_code=422, detail="project_id must identify a registered project")
            project = project_goal_store.get_project(project_id)
            if project is None or project["archived_at"] is not None:
                raise HTTPException(status_code=404, detail="registered project not found")
            actual_root = os.path.realpath(os.path.join(workspace_root, str(project["root"] or "")))
            if not os.path.isdir(actual_root):
                raise HTTPException(status_code=409, detail="registered project root is unavailable")
            relative = os.path.relpath(actual_root, workspace_root)
            if relative == os.pardir or relative.startswith(os.pardir + os.sep) or os.path.isabs(relative):
                raise HTTPException(status_code=422, detail="registered project root escapes the workspace")
            project_root = "." if relative == "." else relative
        identity = f"{workspace_root}\0{project_root}"
        return hashlib.sha256(identity.encode("utf-8")).hexdigest()

    def _parallel_project(project_id: object) -> dict[str, Any] | None:
        """The registered project named by ``project_id``, or None for a workspace preview.

        Kept separate from the operation rewriting because the project's own root is
        what bounds the snapshot: a preview is limited to the subtree the plan can
        actually name, not to the whole configured workspace.
        """
        if project_id is None:
            return None
        if not isinstance(project_id, str) or not project_id:
            raise HTTPException(status_code=422, detail="project_id must identify a registered project")
        project = project_goal_store.get_project(project_id)
        if project is None or project["archived_at"] is not None:
            raise HTTPException(status_code=404, detail="registered project not found")
        return project

    def _parallel_project_operations(workspace: Workspace, project: dict[str, Any] | None, operations: object) -> object:
        if project is None:
            return operations
        if not isinstance(operations, list):
            return operations
        root = str(project["root"] or "").strip("/")
        scoped: list[dict[str, Any]] = []
        for item in operations:
            if not isinstance(item, dict):
                return operations
            updated = dict(item)
            for field in ("path", "to"):
                value = updated.get(field)
                if value is None:
                    continue
                if not isinstance(value, str) or not value:
                    raise HTTPException(status_code=422, detail=f"operation {field} must be a project-relative path")
                joined = "/".join(part for part in (root, value) if part and part != ".")
                try:
                    workspace.resolve(joined)
                except Exception as exc:
                    raise HTTPException(status_code=422, detail="operation path escapes the registered project") from exc
                updated[field] = joined
            scoped.append(updated)
        return scoped

    def _reconcile_parallelworld_preview(metadata: dict[str, Any]) -> dict[str, Any]:
        execution_id = metadata.get("execution_id")
        if not isinstance(execution_id, str) or not execution_id:
            return metadata
        execution = engine.record(execution_id)
        if execution is None or execution.state.value in {"executing","running","waiting_permission","awaiting_approval"}:
            return metadata
        nodes = [node for node in execution.results.values() if isinstance(node,dict)]
        action_nodes = [node for node in nodes if node.get("action_type")]
        all_verified = bool(action_nodes) and all(node.get("verified") is True for node in action_nodes)
        operation_status = metadata["operation_status"]
        for index, operation in enumerate(operation_status):
            if index < len(nodes):
                node = nodes[index]
                operation["state"] = node.get("state",operation.get("state"))
                operation["verified"] = node.get("verified")
                operation["error"] = str(node.get("error") or "")[:240]
        if execution.state.value == "success":
            final = "VERIFIED" if all_verified else "UNVERIFIED"
        elif any(str(node.get("state", "")).casefold() in {"succeeded","success"} for node in nodes):
            final = "PARTIAL"
        else:
            final = "FAILED"
        return project_goal_store.update_parallelworld_preview(
            metadata["preview_id"],review_state=execution.state.value.upper(),execution_id=execution_id,
            operation_status=operation_status,verification={"execution_state":execution.state.value,
                "all_verified":all_verified},
            errors=[str(node.get("error") or "")[:240] for node in nodes if node.get("error")],
            final_outcome=final,occurred_at=datetime.now(UTC).isoformat(),
        ) or metadata

    @app.post("/parallelworld/previews")
    async def parallelworld_preview(request: Request, payload: dict[str, Any]) -> dict[str, Any]:
        _parallel_local(request)
        if "grants" in payload:
            raise HTTPException(status_code=400, detail="permission grants are server-side; use /consents")
        if not engine.registry.has("device.files.preview_plan"):
            raise HTTPException(status_code=409, detail="ParallelWorld preview capability is unavailable")
        workspace = _parallel_workspace()
        project = _parallel_project(payload.get("project_id"))
        operations = _parallel_project_operations(workspace, project, payload.get("operations"))
        action = validate_action({
            "type": "device.files.preview_plan",
            "provider": PROVIDER,
            "parameters": {
                "operations": operations,
                "project_root": str(project["root"] or "").strip("/") if project else "",
            },
        })
        graph = graph_from_actions([action], intent="Preview proposed workspace file operations")
        # The deployment's standing policy, not one written from this request's own
        # graph. A route that supplies its own allow rules authorizes itself: the
        # capability would run whether or not the actor holds the consent it needs.
        # `_context` still refuses a caller-supplied policy, so this is the only
        # policy this preview can run under.
        context = _context(
            {"actor": payload.get("actor")}, app.state.consent_store,
            credential=getattr(request.state, "credential", None),
            credentials=app.state.credentials,
            policy=app.state.standing_policy,
        )
        result = await engine.execute(graph, context)
        body = result.to_dict()
        preview_id = next((str(node.get("result", {}).get("preview_id") or "")
                           for node in body.get("nodes", {}).values()
                           if node.get("action_type") == "device.files.preview_plan"), "")
        body["preview_id"] = preview_id
        saved = parallelworld.get_preview(preview_id) if preview_id else None
        body["source_unchanged"] = bool(saved and parallelworld.check_fresh(workspace, saved))
        if preview_id and saved is not None:
            actor_id = context.actor.id if context.actor is not None else "voiceos-local"
            saved.actor_id = actor_id
            project_id = payload.get("project_id") if isinstance(payload.get("project_id"), str) else None
            targets = sorted({str(item[field]) for item in saved.operations for field in ("path", "to") if item.get(field)})
            operation_status = [{"index":index,"op":item["op"],"path":item.get("path"),
                "to":item.get("to"),"state":"PREVIEWED"} for index,item in enumerate(saved.operations)]
            correlation_id = request.headers.get("x-correlation-id", "")[:120] or uuid.uuid4().hex
            created_at = saved.created_at.isoformat()
            project_goal_store.create_parallelworld_preview(
                preview_id=preview_id, project_id=project_id, actor_id=actor_id,
                workspace_identity=_parallel_workspace_identity(workspace, project_id),
                created_at=created_at, expires_at=(saved.created_at + timedelta(hours=1)).isoformat(),
                summary={"operations":len(saved.operations),**parallelworld.summary_counts(saved),
                    "source_unchanged_during_preview":body["source_unchanged"]},
                source_hashes={path:item["sha256"] for path,item in parallelworld.unchanged_proof(saved).items()},
                target_paths=targets, operation_status=operation_status, correlation_id=correlation_id,
            )
        return body

    @app.get("/parallelworld/previews")
    def parallelworld_history(request: Request, project_id: str | None = None, limit: int = 50, offset: int = 0) -> list[dict[str, Any]]:
        _parallel_local(request)
        if not 1 <= limit <= 100 or offset < 0:
            raise HTTPException(status_code=422, detail="limit must be 1..100 and offset nonnegative")
        scope = _record_scope(request)
        if scope is None:
            context = continuum.context()
            scope = context.actor.id if context.actor is not None else "voiceos-local"
        rows = project_goal_store.list_parallelworld_previews(project_id=project_id,actor_id=scope,limit=limit,offset=offset)
        rows = [_reconcile_parallelworld_preview(row) for row in rows]
        live = {item.preview_id:item for item in parallelworld.list_previews()}
        history: list[dict[str, Any]] = []
        for row in rows:
            record = live.get(row["preview_id"])
            execution = engine.record(row["execution_id"]) if row["execution_id"] else None
            history.append({"preview_id":row["preview_id"],"project_id":row["project_id"],
                "created_at":row["created_at"],"expires_at":row["expires_at"],
                "operations":row["summary"].get("operations",0),**row["summary"],
                "review_state":row["review_state"],"final_outcome":row["final_outcome"],
                "preview_available":record is not None,"apply_started":bool(row["execution_id"]),
                "apply_execution_id":row["execution_id"],
                "apply_state":execution.state.value if execution is not None else row["review_state"],
                "events":row["events"]})
        return history

    @app.get("/parallelworld/previews/{preview_id}")
    def parallelworld_get(request: Request, preview_id: str) -> dict[str, Any]:
        _parallel_local(request)
        scope = _record_scope(request)
        metadata = project_goal_store.get_parallelworld_preview(preview_id)
        if metadata is not None:
            metadata = _reconcile_parallelworld_preview(metadata)
        record = parallelworld.get_preview(preview_id)
        if metadata is None or (scope is not None and metadata["actor_id"] != scope):
            raise HTTPException(status_code=404, detail="preview not found")
        result: dict[str, Any] = {"preview_id":preview_id,"project_id":metadata["project_id"],
            "created_at":metadata["created_at"],"expires_at":metadata["expires_at"],
            "review_state":metadata["review_state"],"final_outcome":metadata["final_outcome"],
            "execution_id":metadata["execution_id"],"target_paths":metadata["target_paths"],
            "source_hashes":metadata["source_hashes"],"operation_status":metadata["operation_status"],
            "verification":metadata["verification"],"errors":metadata["errors"],"events":metadata["events"],
            "preview_available":record is not None,"requires_new_preview":record is None,
            "permission_requirements":sorted({"file.read", *({"file.delete"} if any(x.get("op")=="trash" for x in metadata["operation_status"]) else set()), *({"file.write"} if any(x.get("op")!="trash" for x in metadata["operation_status"]) else set())})}
        if record is None:
            result["source_current"] = None
            result["source_unchanged_during_preview"] = metadata["summary"].get("source_unchanged_during_preview")
            return result
        if scope is not None and record.actor_id != scope:
            raise HTTPException(status_code=404, detail="preview not found")
        result.update({
            "preview_id": record.preview_id,
            **parallelworld.summary_counts(record),
            "source_unchanged_during_preview": True,
            "apply_started": record.apply_started,
        })
        execution_record = None
        if record.apply_execution_id:
            execution_record = engine.record(record.apply_execution_id)
            if execution_record is not None and (scope is None or execution_record.actor_id == scope):
                result["execution"] = execution_record.model_dump()
        workspace = _parallel_workspace()
        if execution_record is not None and execution_record.state.value == "success":
            result["source_current"] = parallelworld.check_expected(
                workspace, record.after, require_identity=False, scope=record.scope
            )
        else:
            result["source_current"] = parallelworld.check_fresh(workspace, record)
        return result

    # -- ParallelWorld settlement -----------------------------------------
    # The apply route records what each operation wrote and settles its journal entry.
    # A HIGH-risk file write parks for approval, so both the synchronous run and the
    # run resumed by an approval must settle the same way. They share one function so
    # the two paths cannot disagree about what "settled" means.
    def _parallelworld_device_id() -> str:
        """The device the apply actually ran against, or ``""`` if none could be proven.

        The preview record carries no device id, and inventing one would attribute a
        journalled operation to a machine that may not have performed it. The engine's
        own declared id is the honest source; an unattributed deployment records the
        empty string, which is what "unknown device" should look like.
        """
        return _voiceos_local_device_id()

    def _settle_parallelworld_apply(
        preview_id: str, execution_id: str, nodes: dict[str, Any], state: str
    ) -> None:
        """Persist the apply's per-operation outcome and settle its journal.

        Called once, wherever a run reaches a terminal state — the synchronous request
        that returned success, or the approval that resumed a parked one. The digest
        each write produced is read from the executor's own node view (``result.sha256``),
        never from a key it does not emit: an apply that read the wrong field recorded
        every success as ``uncertain``, and so no apply was ever compensation-eligible.

        ``nodes`` is the executor's safe per-node view keyed ``apply_<index>`` and ``state``
        its terminal state string, so the synchronous ``ExecutionResult`` and a stored
        ``ExecutionRecord`` (whose views live under ``.results``) settle identically.
        """
        from actionmesh.voiceos.effect_journal import record_applied_from_nodes

        metadata = project_goal_store.get_parallelworld_preview(preview_id)
        if not isinstance(metadata, dict):
            return
        operations = metadata.get("operation_status") or []
        operation_status: list[dict[str, Any]] = []
        errors: list[str] = []
        # Nodes are keyed ``apply_<index>``; the operation list preserves the preview's
        # order, so the two line up by index.
        action_nodes = [
            nodes.get(f"apply_{index}") for index in range(len(operations))
        ]
        for index, operation in enumerate(operations):
            entry = action_nodes[index]
            node: dict[str, Any] = entry if isinstance(entry, dict) else {}
            node_error = str(node.get("error") or "")[:240]
            if node_error:
                errors.append(node_error)
            operation_status.append({
                "index": index, "op": operation.get("op"), "path": operation.get("path"),
                "to": operation.get("to"), "state": node.get("state", "not_started"),
                "verified": node.get("verified"), "error": node_error,
            })
        pending = state in {"waiting_permission", "awaiting_approval"}
        if pending:
            final_outcome = "AWAITING_APPROVAL"
        elif state == "success":
            all_verified = all(
                item.get("verified") is True for item in operation_status
            ) if operation_status else False
            final_outcome = "VERIFIED" if all_verified else "UNVERIFIED"
        elif any(item["state"] in {"success", "succeeded"} for item in operation_status):
            final_outcome = "PARTIAL"
        else:
            final_outcome = "FAILED"
        verification = {
            "checks": sum(1 for node in nodes.values() if isinstance(node, dict)
                          and node.get("verification") is not None),
            "verified": sum(1 for node in nodes.values() if isinstance(node, dict)
                            and node.get("verified") is True),
            "all_verified": state == "success" and bool(nodes)
            and all(item.get("verified") is True for item in operation_status),
            "state": state,
        }
        if not pending:
            journal_store = getattr(app.state, "mission_store", None)
            if journal_store is not None:
                record_applied_from_nodes(
                    journal_store, preview_id, nodes, len(operations),
                )
        project_goal_store.update_parallelworld_preview(
            preview_id, review_state="AWAITING_APPROVAL" if pending else state.upper(),
            execution_id=execution_id, operation_status=operation_status,
            verification=verification, errors=errors, final_outcome=final_outcome,
            occurred_at=datetime.now(UTC).isoformat(),
            approval_reference=f"execution:{execution_id}" if pending else "",
        )

    def _parallelworld_listener(event: Any) -> None:
        """Settle a parked apply's journal the moment an approval resumes it to a finish.

        An apply that parks for approval returns before any operation runs, so the route
        that requested it has nothing to settle. The resumed run finishes on the
        ``/approvals`` request, which has no knowledge of ParallelWorld. This listener is
        the in-process wiring that closes that gap, keyed on the execution id the preview
        recorded. ``_settle_parallelworld_apply`` is idempotent, so a terminal event the
        request also settled simply settles again to the same values.
        """
        event_type = str(getattr(event, "event_type", "") or "")
        if event_type != "execution.completed":
            return
        payload = getattr(event, "payload", None) or {}
        state = str(payload.get("state", "")) if isinstance(payload, dict) else ""
        execution_id = str(getattr(event, "execution_id", "") or "")
        if not execution_id or state in {"waiting_permission", "awaiting_approval"}:
            return
        with contextlib.suppress(Exception):
            record = engine.record(execution_id)
            if record is None:
                return
            # The preview is scoped to the actor that created it, which is the actor the
            # resumed execution carries; querying by that actor keeps the scan bounded.
            for row in project_goal_store.list_parallelworld_previews(
                actor_id=record.actor_id, limit=100, offset=0,
            ):
                if row.get("execution_id") != execution_id:
                    continue
                _settle_parallelworld_apply(
                    row["preview_id"], execution_id, record.results, record.state.value,
                )
                return

    _parallelworld_hub = getattr(engine, "events", None)
    _parallelworld_add = getattr(_parallelworld_hub, "add_listener", None)
    if callable(_parallelworld_add):
        _parallelworld_add(_parallelworld_listener)

    @app.post("/parallelworld/previews/{preview_id}/apply")
    async def parallelworld_apply(request: Request, preview_id: str, payload: dict[str, Any]) -> dict[str, Any]:
        _parallel_local(request)
        if "grants" in payload:
            raise HTTPException(status_code=400, detail="permission grants are server-side; use /consents")
        workspace = _parallel_workspace()
        metadata = project_goal_store.get_parallelworld_preview(preview_id)
        scope = _record_scope(request)
        if metadata is None or (scope is not None and metadata["actor_id"] != scope):
            raise HTTPException(status_code=404, detail="preview not found or expired")
        selected_project = payload.get("project_id")
        if selected_project != metadata["project_id"]:
            raise HTTPException(status_code=409, detail="selected project does not match this preview; select its project and preview again")
        current_identity = _parallel_workspace_identity(workspace, metadata["project_id"])
        if current_identity != metadata["workspace_identity"]:
            raise HTTPException(status_code=409, detail="preview project root changed; create a fresh preview")
        record = parallelworld.get_preview(preview_id)
        if record is None:
            raise HTTPException(status_code=404, detail="preview not found or expired")
        if scope is not None and record.actor_id != scope:
            raise HTTPException(status_code=404, detail="preview not found or expired")
        try:
            record = parallelworld.reserve_apply(workspace, preview_id)
        except ProviderError as exc:
            raise HTTPException(status_code=409, detail=str(exc)) from exc
        # Build the graph with its undos attached, so a later operation failing rolls
        # back the verified ones the engine runs through the ordinary compensation path.
        # The manifest states which effects would stand on rollback, so a person can see
        # that before the apply rather than after a partial failure.
        from actionmesh.voiceos.realityfork_apply import (
            UnsupportedOperation,
            build_compensating_graph,
            irreversible_applies,
        )

        try:
            graph, planned = build_compensating_graph(
                record, before=getattr(record, "before", {}) or {},
                intent=f"Apply approved ParallelWorld preview {preview_id}",
            )
        except UnsupportedOperation as exc:
            raise HTTPException(status_code=422, detail=str(exc)) from exc
        rollback = {
            "compensatable": sum(1 for item in planned if item["reversible"]),
            "irreversible": irreversible_applies(planned),
        }
        # The deployment's standing policy. Compensation is authorized by the same
        # policy as the forward operations and by the actor's consents — never by the
        # graph builder labelling a node "compensation". A route that wrote its own
        # rules here would let an undo reach a capability the actor holds no grant for,
        # and would let a HIGH-risk apply run with no file.write consent at all.
        context = _context(
            {"actor": payload.get("actor")}, app.state.consent_store,
            credential=getattr(request.state, "credential", None),
            credentials=app.state.credentials,
            policy=app.state.standing_policy,
        )
        # Write what each operation is about to do, and capture the content an undo would
        # restore, *before* the dispatch. A crash after this leaves a question the
        # reconciler can answer; a crash before it leaves nothing to reconcile, which is
        # correct because nothing happened. The captured originals live in the store's own
        # table with their own retention, so they are not lost with the process.
        from actionmesh.voiceos.effect_journal import record_prepared

        # The operation journal lives on the mission store, which owns those tables:
        # the project store keeps registrations, not execution evidence.
        journal_store = getattr(app.state, "mission_store", None)
        if journal_store is not None:
            # Scope and device come from what the route actually holds. `PreviewRecord`
            # has neither field — reading `record.project_id`/`record.device_id` with a
            # `getattr` default recorded every apply against the empty project and the
            # empty device, so a journalled operation could never be found by either.
            record_prepared(
                journal_store, record, planned,
                actor_id=str((payload.get("actor") or {}).get("id") or ""),
                device_id=_parallelworld_device_id(),
                project_id=str(metadata.get("project_id") or ""),
            )
        result = await engine.execute(graph, context)
        record.apply_execution_id = result.execution_id
        body = result.to_dict()
        body["preview_id"] = preview_id
        # What would stand if a later operation failed, stated up front — and the
        # engine's own compensation outcome after the fact. Neither is inferred here:
        # `rollback` is computed from the graph the engine ran and `compensations` is
        # the engine's report of what it actually undid.
        body["rollback"] = {
            **rollback,
            "attempted": len(result.compensations),
            "required": result.compensation_required,
            "outcomes": [item.to_dict() for item in result.compensations],
        }
        # Persist the per-operation outcome and settle the journal in one place, shared
        # with the approval-resumed path. Reading the digest from `observed` here recorded
        # every success as `uncertain`: the executor emits `result`, never `observed`.
        _settle_parallelworld_apply(
            preview_id, result.execution_id, body.get("nodes", {}), result.state.value,
        )
        body["independent_verification"] = {
            "checks": sum(1 for node in result.nodes.values() if node.verification is not None),
            "verified": sum(1 for node in result.nodes.values() if node.verified is True),
            "all_verified": result.state.value == "success" and bool(result.nodes) and result.all_verified,
            "state": result.state.value,
        }
        return body

    @app.post("/parallelworld/compensations")
    async def parallelworld_compensation(request: Request, payload: dict[str, Any]) -> dict[str, Any]:
        """Undo one settled, still-applicable file operation on a person's request.

        Rollback already runs automatically inside an apply that fails. This is the other
        half — a person asking, after a *successful* apply, to put one file back — and it
        is a consequential operation in its own right: it goes through the same
        ``PolicyEngine`` and approval path as every other write. The route decides nothing
        about safety itself. Whether the undo may proceed is the journal's answer
        (``compensation_eligibility``); what runs is the existing ``undo_for`` capability,
        dispatched through ``engine.execute``.

        The one deliberate front-gate is the after-state: an operation that never settled
        ``verified`` is refused before eligibility is asked, because "restore over an
        unknown" is exactly the guess compensation exists to prevent.
        """
        _parallel_local(request)
        if "grants" in payload:
            raise HTTPException(status_code=400, detail="permission grants are server-side; use /consents")
        preview_id = payload.get("preview_id")
        path_value = payload.get("path")
        if not isinstance(preview_id, str) or not preview_id.strip():
            raise HTTPException(status_code=422, detail="preview_id is required")
        if not isinstance(path_value, str) or not path_value.strip():
            raise HTTPException(status_code=422, detail="path must name the file to restore")
        workspace = _parallel_workspace()
        metadata = project_goal_store.get_parallelworld_preview(preview_id)
        scope = _record_scope(request)
        if metadata is None or (scope is not None and metadata["actor_id"] != scope):
            raise HTTPException(status_code=404, detail="preview not found")
        journal_store = getattr(app.state, "mission_store", None)
        if journal_store is None:
            raise HTTPException(status_code=409, detail="the operation journal is unavailable")

        from actionmesh.agent.files import FilesEngine
        from actionmesh.voiceos.effect_journal import (
            compensation_eligibility,
            operation_for,
            record_prepared,
        )
        from actionmesh.voiceos.realityfork_apply import undo_for

        # The operation's path is the one the journal recorded. The request names it so a
        # person can point at one file; a path the manifest did not write has no journal
        # row and is refused below rather than matching some other operation.
        entry = operation_for(journal_store, preview_id, path_value)
        if entry is None:
            raise HTTPException(
                status_code=404,
                detail="no recorded operation for that path in this preview",
            )
        if str(entry.get("state") or "") != "verified":
            raise HTTPException(
                status_code=409,
                detail=(
                    "this operation is not settled as verified, so what it wrote cannot "
                    "be established; it cannot be compensated"
                ),
            )
        after_digest = str(entry.get("after_digest") or "")
        try:
            resolved = workspace.resolve(path_value, must_exist=True)
            current = FilesEngine(workspace).hash(resolved.relative)
        except Exception as exc:
            raise HTTPException(
                status_code=409, detail=f"the file to restore is unavailable: {exc}"
            ) from exc
        current_digest = str(current.get("sha256") or "")
        # Every condition, from the one function that owns them, against the *forward*
        # manifest — the operation whose effect is being reversed. No reimplementation:
        # a second copy of these rules is a second answer that can drift from the first.
        eligibility = compensation_eligibility(
            journal_store, manifest_id=preview_id, path=path_value,
            current_digest=current_digest,
        )
        if not eligibility.get("eligible"):
            raise HTTPException(status_code=409, detail=str(eligibility.get("reason") or "not eligible"))
        restore_text = eligibility.get("restore")
        if not isinstance(restore_text, str):
            raise HTTPException(status_code=409, detail="the captured original is unavailable")

        # The undo capability, built by the existing helper from the recorded operation.
        # It is the same shape the automatic rollback uses, so there is one definition of
        # "how this operation is undone" and not two.
        operation = {"op": _operation_kind_for_undo(entry), "path": path_value}
        before_capture = {path_value: {"content": restore_text}}
        undo = undo_for(operation, before_capture)
        if undo is None:
            raise HTTPException(
                status_code=409,
                detail="this operation has no compensating action this build can perform",
            )
        # Precondition the restore on the exact bytes this apply wrote, so a file someone
        # changed since is refused at the resource even if the journal check above raced.
        undo_parameters = dict(undo["parameters"])
        if after_digest:
            undo_parameters["expected_sha256"] = after_digest
        action = validate_action({
            "type": undo["type"], "provider": PROVIDER, "parameters": undo_parameters,
        })
        graph = graph_from_actions(
            [action], intent=f"Compensate {path_value} from preview {preview_id}",
        )
        # The deployment's standing policy and the actor's own consents, exactly as the
        # apply routes build it. The graph builder labelling nothing here: a compensation
        # is authorized by the same rules as the write it reverses.
        context = _context(
            {"actor": payload.get("actor")}, app.state.consent_store,
            credential=getattr(request.state, "credential", None),
            credentials=app.state.credentials,
            policy=app.state.standing_policy,
        )
        # Journal the compensation as its own operation before it dispatches, so a crash
        # leaves a reconcilable row like any other write. It is keyed under its own
        # manifest id so it cannot collide with the forward operation of the same path.
        # Its original content is not re-captured: the forward capture (retention-managed)
        # already holds what this undo restores, and copying it would be a second copy the
        # retention rules do not cover.
        from types import SimpleNamespace

        manifest_id = _compensation_manifest_id(preview_id)
        record_prepared(
            journal_store,
            SimpleNamespace(preview_id=manifest_id, scope="", before={}),
            [{"index": 0, "path": path_value, "apply": undo["type"], "reversible": False}],
            actor_id=str((payload.get("actor") or {}).get("id") or ""),
            device_id=_parallelworld_device_id(),
            project_id=str(metadata.get("project_id") or ""),
        )
        result = await engine.execute(graph, context)
        body = result.to_dict()
        body["preview_id"] = preview_id
        body["compensates"] = path_value
        body["expected_digest"] = after_digest
        # Tie the journalled compensation to the execution that carries it, so the verify
        # route can tell "parked for a person" from "ran" without guessing.
        from actionmesh.voiceos.effect_journal import attach_execution

        attach_execution(journal_store, manifest_id, path_value, execution_id=result.execution_id)
        if result.state.value in {"waiting_permission", "awaiting_approval"}:
            # Parked for approval: the compensation did not run. Leave its journal row
            # in-flight so reconciliation sees it, and do not claim a restore.
            body["independent_verification"] = {
                "restored_sha256": "", "expected_sha256": _digest_of_text(restore_text),
                "verified": False, "state": result.state.value,
            }
            body["compensated"] = False
            return body
        _verify_compensation(
            preview_id, manifest_id, path_value, restore_text, result.state.value, body,
        )
        return body

    @app.post("/parallelworld/compensations/{preview_id}/verify")
    async def parallelworld_compensation_verify(
        request: Request, preview_id: str, payload: dict[str, Any],
    ) -> dict[str, Any]:
        """Independently confirm a compensation that parked for approval, then settle it.

        A compensation is a HIGH-risk write, so it parks exactly as the apply did. When a
        person approves it, the write runs on the ``/approvals`` request — which does not
        know this route existed. This endpoint is the re-check: it re-reads the file and
        settles the compensation's journal row from what is actually there, refusing to
        report a restore the filesystem does not show.
        """
        _parallel_local(request)
        if "grants" in payload:
            raise HTTPException(status_code=400, detail="permission grants are server-side; use /consents")
        path_value = payload.get("path")
        if not isinstance(path_value, str) or not path_value.strip():
            raise HTTPException(status_code=422, detail="path must name the restored file")
        metadata = project_goal_store.get_parallelworld_preview(preview_id)
        scope = _record_scope(request)
        if metadata is None or (scope is not None and metadata["actor_id"] != scope):
            raise HTTPException(status_code=404, detail="preview not found")
        journal_store = getattr(app.state, "mission_store", None)
        if journal_store is None:
            raise HTTPException(status_code=409, detail="the operation journal is unavailable")
        manifest_id = _compensation_manifest_id(preview_id)
        from actionmesh.voiceos.effect_journal import operation_for

        entry = operation_for(journal_store, manifest_id, path_value)
        if entry is None:
            raise HTTPException(status_code=404, detail="no recorded compensation for that path")
        # A compensation is a HIGH-risk write and parks for approval exactly as the apply
        # did; approving it runs the write on the /approvals request, which does not know
        # this route. Until a person has approved it the execution is still waiting, and
        # reading the file now would report a restore that has not happened.
        execution_id = str(entry.get("execution_id") or "")
        execution = engine.record(execution_id) if execution_id else None
        state = execution.state.value if execution is not None else str(entry.get("state") or "")
        if state in {"waiting_permission", "awaiting_approval"}:
            raise HTTPException(
                status_code=409,
                detail="the compensation is still awaiting approval; approve it, then verify",
            )
        body: dict[str, Any] = {"preview_id": preview_id, "compensates": path_value}
        # The compensation did not capture an original of its own — the forward apply's
        # capture is what the undo restores — so the expected digest is that capture's.
        expected = _compensation_restore_digest(preview_id, entry)
        _verify_compensation(
            preview_id, manifest_id, path_value, None, state, body, expected_digest=expected,
        )
        return body

    def _verify_compensation(
        preview_id: str, manifest_id: str, path_value: str, restore_text: str | None,
        state: str, body: dict[str, Any], *, expected_digest: str | None = None,
    ) -> None:
        """Re-read the file and settle the compensation row from the observation.

        ``restore_text`` is the captured original the synchronous route holds; the verify
        route passes ``None`` and supplies ``expected_digest`` from the recorded forward
        capture instead, so neither path trusts the executor's own success claim.
        """
        from actionmesh.voiceos.effect_journal import settle_for_path

        workspace = _parallel_workspace()
        observed_digest = ""
        with contextlib.suppress(Exception):
            from actionmesh.agent.files import FilesEngine

            observed = FilesEngine(workspace).hash(
                workspace.resolve(path_value, must_exist=True).relative
            )
            observed_digest = str(observed.get("sha256") or "")
        if expected_digest is None:
            expected_digest = _digest_of_text(restore_text) if restore_text is not None else ""
        verified = bool(
            state == "success" and observed_digest and observed_digest == expected_digest
        )
        body["independent_verification"] = {
            "restored_sha256": observed_digest,
            "expected_sha256": expected_digest,
            "verified": verified,
            "state": state,
        }
        settle_for_path(
            getattr(app.state, "mission_store", None), manifest_id, path_value,
            state="verified" if verified else ("failed" if state != "success" else "uncertain"),
            after_digest=observed_digest if verified else "",
        )
        body["compensated"] = verified

    def _compensation_restore_digest(preview_id: str, entry: dict[str, Any]) -> str:
        """The digest the restored content should hash to, from the forward capture.

        The compensation did not capture an original of its own — the forward apply's
        capture is what the undo restores — so the expected digest is that capture's.
        """
        journal_store = getattr(app.state, "mission_store", None)
        if journal_store is None:
            return ""
        capture = journal_store.get_capture(preview_id, str(entry.get("path") or ""))
        if not isinstance(capture, dict):
            return ""
        return _digest_of_text(str(capture.get("content") or ""))

    def _compensation_manifest_id(preview_id: str) -> str:
        """The journal manifest the compensation operations are written under.

        A distinct id so a compensation never collides with the forward operation of the
        same path in the same preview.
        """
        return f"{preview_id}:compensation"

    def _operation_kind_for_undo(entry: dict[str, Any]) -> str:
        """The preview verb an undo dispatches on, from the journalled capability.

        ``undo_for`` dispatches on ``op``: ``create`` is undone by trashing the file it
        made, ``edit``/``copy`` by restoring captured content. The journal records the
        applied capability, not the verb, so the mapping is read back here rather than
        stored a second time.
        """
        capability = str(entry.get("capability") or "")
        return "create" if capability == "device.files.create" else "edit"

    def _digest_of_text(text: str) -> str:
        return hashlib.sha256(text.encode("utf-8")).hexdigest()

    # -- automations (C39) -------------------------------------------------
    #
    # A saved automation is *intent*: a name, a plan, a trigger. Creating one grants
    # nothing, editing one grants nothing, and scheduling one grants nothing — there is
    # no field in the stored shape where a grant could live. Every run is a fresh
    # session through the same orchestrator, so every step is authorised against
    # whoever is running it, at the moment it runs.

    def _automation_load(request: Request, workflow_id: str) -> Workflow:
        """One workflow, scoped exactly like an execution record.

        ``None`` from ``_record_scope`` is the machine's own operator and sees every
        automation on it; a credential sees only the ones its actor owns. One answer
        for "never existed" and "exists, not yours", as everywhere else.
        """
        workflow = _automation_store().get_workflow(workflow_id)
        scope = _record_scope(request)
        if workflow is None or (scope is not None and workflow.actor_id != scope):
            raise HTTPException(status_code=404, detail="automation not found")
        return workflow

    def _automation_view(workflow: Workflow) -> dict[str, Any]:
        out = workflow.to_dict()
        # The description is prose *about* the stored plan, generated on read. It is
        # not stored, so an edited plan cannot keep saying what it used to do.
        try:
            names = {
                device.device_id: device.name
                for device in app.state.devices.all_devices()
            }
        except Exception:
            names = {}
        out["description_text"] = describe_workflow(workflow, devices=names)
        out["trigger_kind"] = workflow.trigger_kind()
        return out

    def _automation_save(workflow: Workflow) -> Workflow:
        schedule_next(workflow, now=None)
        workflow.touch()
        _automation_store().save_workflow(workflow)
        return workflow

    @app.post("/automations/draft")
    def automation_draft(request: Request, payload: dict[str, Any]) -> dict[str, Any]:
        """Read a sentence into a *draft*. **Nothing is stored and nothing runs.**

        The steps can only come from an operator-authored template; a sentence with no
        matching template gets a trigger and an empty plan, plus the reason. A model is
        never asked to write a step here — see ``workflow_draft`` for why.
        """
        _throttle("voiceos", _credential_key(request))
        sentence = payload.get("text")
        if not isinstance(sentence, str):
            raise HTTPException(status_code=400, detail="text must be a string")
        actor = _voiceos_actor(request, payload)
        source = load_templates(
            os.getenv("ACTIONMESH_VOICEOS_TASKS", "").strip() or None,
            app.state.engine.registry.has,
        )
        proposed = workflow_draft(sentence, templates=source.templates, actor_id=actor)
        out = proposed.to_dict()
        out["refused_templates"] = list(source.refusals)
        # The exact body a save would accept, so the review screen shows what would be
        # written rather than a summary that could differ from it.
        out["proposal"] = draft_to_body(proposed)
        return out

    @app.get("/automations")
    def automations_list(request: Request, limit: int = 100) -> dict[str, Any]:
        """The library. Scoped to the caller, with the honest durability note."""
        if limit < 1 or limit > 500:
            raise HTTPException(status_code=400, detail="limit must be between 1 and 500")
        scope = _record_scope(request)
        workflows = _automation_store().list_workflows(scope, limit=limit)
        scheduler = _automation_scheduler()
        return {
            "workflows": [_automation_view(workflow) for workflow in workflows],
            # An in-memory store means these do not survive a restart, and saying so
            # here is the only place the user would find out before it matters.
            "note": str(getattr(app.state, "automation_store_note", "") or ""),
            "scheduler": scheduler.status(),
            "missed_at_startup": len(
                getattr(app.state, "startup_automation_missed", ()) or ()
            ),
        }

    @app.get("/automations/status")
    def automations_status(request: Request) -> dict[str, Any]:
        """Whether the local ticker is alive, and what can trigger a run."""
        _record_scope(request)
        out = _automation_scheduler().status()
        out["note"] = str(getattr(app.state, "automation_store_note", "") or "")
        out["missed_cutoff"] = _automation_scheduler().missed_cutoff()
        return out

    @app.get("/automations/runs")
    def automations_runs(
        request: Request, limit: int = 50, workflow_id: str = ""
    ) -> dict[str, Any]:
        """Run history: what actually happened, including what was missed."""
        if limit < 1 or limit > 200:
            raise HTTPException(status_code=400, detail="limit must be between 1 and 200")
        scope = _record_scope(request)
        runs = _automation_store().list_runs(
            actor_id=scope, workflow_id=workflow_id or None, limit=limit
        )
        return {
            "runs": [dict(run.to_dict(), summary=summarize_run(run)) for run in runs]
        }

    @app.post("/automations")
    def automations_create(request: Request, payload: dict[str, Any]) -> dict[str, Any]:
        """Store a plan. It confers no permission and starts nothing."""
        _throttle("voiceos", _credential_key(request))
        actor = _voiceos_actor(request, payload)
        if "grants" in payload or "permissions" in payload:
            raise HTTPException(
                status_code=400,
                detail="an automation cannot carry permissions; consent is granted at /consents",
            )
        try:
            workflow = validate_workflow(
                payload,
                actor_id=actor,
                known_action=app.state.engine.registry.has,
                workflow_id=new_workflow_id(),
            )
        except WorkflowError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc
        _automation_save(workflow)
        out = _automation_view(workflow)
        out["runs_nothing"] = (
            "saved. Nothing has run and no permission was granted; a run is "
            "authorised when it happens."
        )
        return out

    @app.get("/automations/{workflow_id}")
    def automations_get(request: Request, workflow_id: str) -> dict[str, Any]:
        _record_scope(request)
        return _automation_view(_automation_load(request, workflow_id))

    @app.put("/automations/{workflow_id}")
    def automations_edit(
        request: Request, workflow_id: str, payload: dict[str, Any]
    ) -> dict[str, Any]:
        """Replace a plan. The same validation a create goes through, no shortcuts."""
        _throttle("voiceos", _credential_key(request))
        existing = _automation_load(request, workflow_id)
        if "grants" in payload or "permissions" in payload:
            raise HTTPException(
                status_code=400,
                detail="an automation cannot carry permissions; consent is granted at /consents",
            )
        body = dict(payload)
        # The owner is the stored one, never the body's. An edit cannot transfer an
        # automation to another actor, which would be one actor arming another's run.
        body.pop("actor_id", None)
        body.pop("actor", None)
        try:
            workflow = validate_workflow(
                body,
                actor_id=existing.actor_id,
                known_action=app.state.engine.registry.has,
                workflow_id=workflow_id,
            )
        except WorkflowError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc
        # Creation time and the last run's outcome are facts about the past; an edit
        # does not rewrite them.
        workflow.created_at = existing.created_at
        workflow.last_run_at = existing.last_run_at
        workflow.last_run_id = existing.last_run_id
        workflow.last_state = existing.last_state
        _automation_save(workflow)
        return _automation_view(workflow)

    @app.post("/automations/{workflow_id}/enabled")
    def automations_enabled(
        request: Request, workflow_id: str, payload: dict[str, Any]
    ) -> dict[str, Any]:
        """Arm or disarm. Disarming stops *future* occurrences; a live run is not killed."""
        _throttle("voiceos", _credential_key(request))
        workflow = _automation_load(request, workflow_id)
        enabled = payload.get("enabled")
        if not isinstance(enabled, bool):
            raise HTTPException(status_code=400, detail="enabled must be true or false")
        workflow.enabled = enabled
        _automation_save(workflow)
        out = _automation_view(workflow)
        if not enabled:
            out["detail"] = (
                "disabled. No schedule or event will start it; a run already in "
                "progress is not stopped by this."
            )
        return out

    def _local_automation_target(request: Request, workflow: Workflow) -> str:
        """The computer a press that named none should be aimed at, or ``""``.

        The orchestrator refuses a step with no target once an execution device
        exists, which is correct: an unaimed step must not silently become a local
        one. But the operator pressing "run now" inside the desktop shell *is* on this
        laptop, and a plan saved without a target would otherwise be unrunnable from
        the one button that exists for running it.

        So exactly one reading is offered, and only where it cannot mean something
        else: a request that carries a credential came from a device, and a request on
        loopback came from the machine's own operator. Either way the press is local.

        The target itself is *not* re-derived here. It is the same
        ``default_target`` a VoiceOS conversation with no selection gets: the declared
        local device, else the single online execution device, else nothing — an
        offline or ambiguous set is never chosen, it is left unanswered. An ambiguous
        answer is reported in the run rather than resolved by picking one.

        Anything else gets ``""`` — unchanged behaviour, so a press from elsewhere
        with no target is still refused or reported rather than quietly aimed. A step
        that names its own computer is never reached here (the orchestrator prefers
        it), and a workflow that already names one is honoured as stored.
        """
        if workflow.device_id:
            return workflow.device_id
        credential = getattr(request.state, "credential", None)
        if credential is None and not _is_local(request):
            return ""
        return _voiceos_default_target().device_id

    @app.post("/automations/{workflow_id}/run")
    async def automations_run(
        request: Request, workflow_id: str, payload: dict[str, Any]
    ) -> dict[str, Any]:
        """Press run. This is a fresh session authorised against an actor, now.

        A previous approval does not carry over: the run builds its context from the
        credential (or the automation's owner) exactly as
        ``/voiceos/sessions/{id}/run`` does, so every step is decided again, now.
        """
        credential = getattr(request.state, "credential", None)
        _throttle("execute", _credential_key(request))
        workflow = _automation_load(request, workflow_id)
        # A bare press from the machine's own operator names nobody, and an execution
        # with no actor identity is denied by the policy engine before its grants are
        # even consulted -- every step would fail with "missing actor identity" and a
        # correctly-granted operator could never run their own automation. So the local
        # operator runs it *as the automation's owner*, which is the actor that owns
        # whatever consent exists. The owner is read from the stored workflow, never
        # from the body; a credential still pins the actor to itself, and a body that
        # names someone else is still refused by ``_context``.
        body = dict(payload)
        if credential is None and body.get("actor") is None and workflow.actor_id:
            body["actor"] = {"id": workflow.actor_id, "kind": "user"}
        try:
            context = _context(
                body,
                app.state.consent_store,
                credential=credential,
                credentials=app.state.credentials,
                # The deployment's standing policy, like every other dispatch route. Left
                # out, `_context` fell back to an empty policy, which denies everything —
                # so a correctly-configured deployment could never run its own saved
                # automation. That failed closed rather than open, but it was still wrong.
                policy=app.state.standing_policy,
            )
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc
        # The same reasoning one layer down: a plan whose steps name no computer has
        # no target, and the orchestrator refuses an unselected step once an execution
        # device exists -- which would make every saved plan unrunnable from this button.
        # The machine's own operator pressing "run now" in the desktop shell *is* on
        # the laptop, so "this laptop" is the honest reading of that press.
        #
        # That reading is only taken when it cannot mean something else: the request
        # carries a credential (so it comes from a device, not a person elsewhere), or
        # it arrives on loopback (so it is the local operator). A body that names a
        # computer still wins, a step that names one is never rewritten, and an
        # unselected press that is neither is left unselected -- it is then refused or
        # refused-and-reported exactly as before, rather than quietly aimed somewhere.
        default_target = _local_automation_target(request, workflow)
        run = await _automation_scheduler().run_now(
            workflow, context=context, default_device_id=default_target
        )
        return dict(run.to_dict(), summary=summarize_run(run))

    @app.delete("/automations/{workflow_id}")
    def automations_delete(request: Request, workflow_id: str) -> dict[str, Any]:
        """Remove a plan. Its run history stays: it is a record, not a child."""
        _throttle("voiceos", _credential_key(request))
        _automation_load(request, workflow_id)
        deleted = _automation_store().delete_workflow(workflow_id)
        return {
            "deleted": deleted,
            "runs_kept": True,
            "detail": "the plan is gone; what it did in the past is still in the history",
        }

    return app


app = create_app()

__all__ = ["app", "create_app"]
