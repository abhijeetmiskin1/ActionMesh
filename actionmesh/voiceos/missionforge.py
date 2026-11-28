"""MissionForge — typed mission templates that compile into the existing lifecycle.

A template is not a second kind of mission. It is a **checked description of one**, whose
only job is to turn a handful of named parameters into exactly the mission fields the
create route already validates. That constraint is the whole design:

* A template may set an objective, a resource, success conditions, a recovery policy and a
  repair ceiling. Nothing else.
* It can never set authority. There is no field for grants, permissions, an actor, a
  device or a raw action, and a parameter that tries to add one is refused rather than
  filtered out — a filtered request looks accepted.
* Every contract kind a template emits must be one :class:`RuntimeObserver` can actually
  observe, and a template that repairs must name a resource whose repair is supported.
  A template offering a mission this build cannot monitor would produce a mission that
  reads ``UNKNOWN`` forever, which is a worse answer than a refusal at creation.
* The compiled result is data a person can read before anything runs. It carries no
  executable content, no shell, no path, no model output.

Ten templates ship here, each a policy profile over the same small capability set rather
than a separate engine: a service that must answer, a checksum that must hold, a file that
must exist, an app that must run, and the repair settings a person would choose for each.
"""

from __future__ import annotations

import re
from dataclasses import dataclass, field
from typing import Any

#: Contract kinds this build can observe *and* whose repair path is implemented. Kept
#: here as data so the check is one comparison rather than a branch per template, and so
#: a contract added to the observer without a repair path is visibly missing here.
OBSERVABLE_CONTRACTS: dict[str, frozenset[str]] = {
    # contract kind -> recovery policies that make sense for it
    "http_service": frozenset({"observe_only", "notify_only", "propose_repair",
                               "approval_required", "preauthorized_bounded_repair"}),
    "managed_process": frozenset({"observe_only", "notify_only", "propose_repair",
                                  "approval_required", "preauthorized_bounded_repair"}),
    "app_running": frozenset({"observe_only", "notify_only", "propose_repair",
                              "approval_required", "preauthorized_bounded_repair"}),
    # A file's existence or content is observed but never "repaired" by rewriting it:
    # there is no capability that recreates a file from a template, and inventing one
    # would be a shell with a friendly name.
    "file_exists": frozenset({"observe_only", "notify_only"}),
    "file_sha256": frozenset({"observe_only", "notify_only"}),
}

#: Fields a template is allowed to produce. Anything else is a wiring defect in the
#: template itself, caught here rather than by a mission that silently ignores a field.
_COMPILED_FIELDS = frozenset({
    "objective", "resources", "success_conditions", "recovery", "max_repairs",
    "template", "template_version",
})

#: Success-condition fields the runtime actually reads when judging a verdict. A template
#: may set only these: a condition field nobody reads would make the mission's own record
#: claim a check that never happens. For a service the registered row supplies the
#: expected status and health path, so a template cannot, and must not, assert them.
_CONDITION_FIELDS = frozenset({"expected"})

#: Names a parameter may use. Deliberately narrow: a template parameter is substituted
#: into an objective string and a resource name, never into a path, command or action.
_PARAM_NAME = re.compile(r"^[a-z][a-z0-9_]{0,40}$")


class TemplateError(ValueError):
    """A request that cannot be compiled into a mission this build can run."""


@dataclass(frozen=True)
class TemplateParameter:
    """One named input a template needs, with the rule its value must satisfy."""

    name: str
    description: str
    #: ``service`` is a registered managed-service name/id, ``app`` a macOS app name,
    #: ``path`` a workspace-relative path, ``checksum`` a 64-hex digest, ``text`` a
    #: short human phrase. The kind decides validation, not the template author.
    kind: str
    required: bool = True

    def validate(self, value: Any) -> Any:
        if self.kind in {"service", "app"}:
            if not isinstance(value, str) or not value.strip():
                raise TemplateError(f"{self.name} must name a registered {self.kind}")
            cleaned = value.strip()
            if len(cleaned) > 80 or any(ch in cleaned for ch in "\r\n\x00"):
                raise TemplateError(f"{self.name} is not a usable {self.kind} name")
            return cleaned
        if self.kind == "path":
            if not isinstance(value, str) or not value.strip():
                raise TemplateError(f"{self.name} must be a workspace-relative path")
            cleaned = value.strip()
            if cleaned.startswith(("/", "\\")) or "\x00" in cleaned:
                raise TemplateError(f"{self.name} must be workspace-relative")
            if any(part == ".." for part in re.split(r"[\\/]", cleaned)):
                raise TemplateError(f"{self.name} may not traverse upwards")
            return cleaned
        if self.kind == "checksum":
            if not isinstance(value, str) or not re.fullmatch(r"[a-fA-F0-9]{64}", value.strip()):
                raise TemplateError(f"{self.name} must be a 64-character hex SHA-256")
            return value.strip().lower()
        if self.kind == "text":
            if not isinstance(value, str) or not value.strip():
                raise TemplateError(f"{self.name} must be a short phrase")
            cleaned = value.strip()
            if len(cleaned) > 120 or any(ch in cleaned for ch in "\r\n\x00"):
                raise TemplateError(f"{self.name} must be a single line of at most 120 characters")
            return cleaned
        raise TemplateError(f"{self.name} has an unknown parameter kind {self.kind!r}")


@dataclass(frozen=True)
class MissionTemplate:
    """One typed template, and the mission shape it produces."""

    template_id: str
    version: int
    title: str
    summary: str
    parameters: tuple[TemplateParameter, ...]
    #: ``objective`` may reference parameters as ``{name}`` — nothing else is
    #: interpolated, and an unknown placeholder is a template defect, not a request error.
    objective: str
    contract: str
    #: Which parameter names the observed resource (must be kind ``service``/``app``/``path``).
    resource_parameter: str
    #: Extra fields merged into the success condition beyond ``kind``. Each value is
    #: either a parameter name to substitute or a literal; every key must be one the
    #: runtime reads, which is checked at compile time.
    condition_fields: dict[str, Any] = field(default_factory=dict)
    recovery: str = "observe_only"
    max_repairs: int = 0
    tags: tuple[str, ...] = ()


def _expand(text: str, values: dict[str, Any]) -> str:
    """Substitute ``{name}`` for a provided parameter, refusing anything else.

    ``str.format`` is not used: it also understands attribute and index access
    (``{a.__class__}``), which is a way to reach into an object rather than name a
    parameter. A placeholder that is not a known parameter name is a template defect.
    """
    def replace(match: re.Match[str]) -> str:
        name = match.group(1)
        if not _PARAM_NAME.match(name):
            raise TemplateError(f"template references an invalid parameter name {name!r}")
        if name not in values:
            raise TemplateError(f"template references an unknown parameter {name!r}")
        return str(values[name])

    return re.sub(r"\{([^{}]+)\}", replace, text)


def compile_template(template: MissionTemplate, parameters: dict[str, Any]) -> dict[str, Any]:
    """Turn named parameters into the mission fields the create route accepts.

    Returns a plain dict of exactly the fields a mission may be built from. It is
    validated here against the same rules the route applies, so a caller sees one reason
    for a refusal rather than a half-built mission. ``recovery`` can only be *lowered* by
    the request, never raised above the template's own setting.
    """
    if not isinstance(parameters, dict):
        raise TemplateError("parameters must be an object")
    declared = {item.name for item in template.parameters}
    unknown = set(parameters) - declared
    if unknown:
        raise TemplateError(
            "the template takes no parameter(s) " + ", ".join(sorted(unknown))
        )
    values: dict[str, Any] = {}
    for item in template.parameters:
        if item.name in parameters:
            values[item.name] = item.validate(parameters[item.name])
        elif item.required:
            raise TemplateError(f"{item.name} is required by {template.template_id!r}")
        else:
            values[item.name] = ""
    if template.contract not in OBSERVABLE_CONTRACTS:
        raise TemplateError(
            f"{template.template_id!r} names a contract this build cannot observe"
        )
    recovery = template.recovery
    if recovery not in OBSERVABLE_CONTRACTS[template.contract]:
        raise TemplateError(
            f"{template.template_id!r} asks to repair a {template.contract} condition, "
            "which this build has no repair for"
        )
    if template.resource_parameter not in declared:
        raise TemplateError(
            f"{template.template_id!r} does not declare the resource parameter it names"
        )
    resource = values.get(template.resource_parameter, "")
    if not resource:
        raise TemplateError(f"{template.template_id!r} produced no resource to observe")
    objective = _expand(template.objective, values)
    condition: dict[str, Any] = {"kind": template.contract}
    unsupported = set(template.condition_fields) - _CONDITION_FIELDS
    if unsupported:
        raise TemplateError(
            f"{template.template_id!r} sets success-condition fields the runtime does not "
            "read: " + ", ".join(sorted(unsupported))
        )
    for field_name, source in template.condition_fields.items():
        # A value naming a declared parameter is substituted; anything else is a literal
        # the template author wrote, which is how an integer status or a boolean stays an
        # integer or a boolean rather than becoming the string "True".
        condition[field_name] = values[source] if isinstance(source, str) and source in values else source
    compiled = {
        "objective": objective,
        "resources": [resource],
        "success_conditions": [condition],
        "recovery": recovery,
        "max_repairs": int(template.max_repairs),
        "template": template.template_id,
        "template_version": template.version,
    }
    extra = set(compiled) - _COMPILED_FIELDS
    if extra:  # pragma: no cover - a template defect, not a request error
        raise TemplateError(f"a template produced fields a mission may not carry: {extra}")
    return compiled


# -- the shipped templates -------------------------------------------------
#
# Each entry is a policy profile over the same small capability set. They are data: a new
# template is a new entry, not a new code path, and a reviewer can read the whole shipped
# set at once.

_TEMPLATES: tuple[MissionTemplate, ...] = (
    MissionTemplate(
        template_id="keep_service_healthy",
        version=1,
        title="Keep a managed service answering",
        summary=(
            "Observe a registered service's HTTP health. With approval, restart it when "
            "it stops answering; never starts a second one."
        ),
        parameters=(
            TemplateParameter("service", "Registered managed service name", "service"),
        ),
        objective="Keep {service} answering its health endpoint",
        contract="http_service",
        resource_parameter="service",
        recovery="approval_required",
        max_repairs=2,
        tags=("service", "health", "recovery"),
    ),
    MissionTemplate(
        template_id="watch_service_only",
        version=1,
        title="Watch a managed service",
        summary="Observe a service's health and escalate, but never act on it.",
        parameters=(
            TemplateParameter("service", "Registered managed service name", "service"),
        ),
        objective="Watch {service} without changing it",
        contract="http_service",
        resource_parameter="service",
        recovery="observe_only",
        tags=("service", "health"),
    ),
    MissionTemplate(
        template_id="keep_process_running",
        version=1,
        title="Keep a managed process running",
        summary=(
            "Observe a process this agent started. With approval, restart it when it "
            "exits."
        ),
        parameters=(
            TemplateParameter("service", "Registered managed process name", "service"),
        ),
        objective="Keep {service} running",
        contract="managed_process",
        resource_parameter="service",
        recovery="approval_required",
        max_repairs=2,
        tags=("process", "recovery"),
    ),
    MissionTemplate(
        template_id="keep_app_running",
        version=1,
        title="Keep a native app running",
        summary=(
            "Observe a macOS app. With approval, launch it when it is not running. "
            "Requires the operator to have enabled native apps."
        ),
        parameters=(TemplateParameter("app", "The app's name as macOS reports it", "app"),),
        objective="Keep {app} running",
        contract="app_running",
        resource_parameter="app",
        recovery="approval_required",
        max_repairs=1,
        tags=("app", "recovery"),
    ),
    MissionTemplate(
        template_id="protect_file_integrity",
        version=1,
        title="Protect a file's contents",
        summary=(
            "Observe a workspace file's SHA-256 against an expected digest and escalate on "
            "a mismatch. Never rewrites the file."
        ),
        parameters=(
            TemplateParameter("path", "Workspace-relative file path", "path"),
            TemplateParameter("sha256", "The expected SHA-256 digest", "checksum"),
        ),
        objective="Keep {path} at its expected checksum",
        contract="file_sha256",
        resource_parameter="path",
        condition_fields={"expected": "sha256"},
        recovery="observe_only",
        tags=("file", "integrity"),
    ),
    MissionTemplate(
        template_id="watch_file_present",
        version=1,
        title="Watch for a file",
        summary="Observe that a workspace file exists and escalate when it does not.",
        parameters=(TemplateParameter("path", "Workspace-relative file path", "path"),),
        objective="Keep {path} present",
        contract="file_exists",
        resource_parameter="path",
        recovery="observe_only",
        tags=("file",),
    ),
    MissionTemplate(
        template_id="preauthorized_service_repair",
        version=1,
        title="Restart a service without asking",
        summary=(
            "Observe a service and restart it under a bounded preauthorisation: at most "
            "the named attempts, and only through the registered restart capability."
        ),
        parameters=(
            TemplateParameter("service", "Registered managed service name", "service"),
        ),
        objective="Keep {service} answering, repairing it within a bounded budget",
        contract="http_service",
        resource_parameter="service",
        recovery="preauthorized_bounded_repair",
        max_repairs=1,
        tags=("service", "recovery", "autonomous"),
    ),
    MissionTemplate(
        template_id="notify_service_down",
        version=1,
        title="Tell me when a service is down",
        summary="Observe a service and record an escalation when it stops answering.",
        parameters=(
            TemplateParameter("service", "Registered managed service name", "service"),
        ),
        objective="Report when {service} stops answering",
        contract="http_service",
        resource_parameter="service",
        recovery="notify_only",
        tags=("service", "notify"),
    ),
    MissionTemplate(
        template_id="propose_service_repair",
        version=1,
        title="Propose a repair, do not perform it",
        summary=(
            "Observe a service and produce a repair proposal a person can inspect and "
            "approve elsewhere, without this mission dispatching it."
        ),
        parameters=(
            TemplateParameter("service", "Registered managed service name", "service"),
        ),
        objective="Propose a repair when {service} stops answering",
        contract="http_service",
        resource_parameter="service",
        recovery="propose_repair",
        tags=("service", "propose"),
    ),
    MissionTemplate(
        template_id="watch_app_only",
        version=1,
        title="Watch a native app",
        summary="Observe whether a macOS app is running and escalate, without launching it.",
        parameters=(TemplateParameter("app", "The app's name as macOS reports it", "app"),),
        objective="Watch whether {app} is running",
        contract="app_running",
        resource_parameter="app",
        recovery="observe_only",
        tags=("app",),
    ),
)

_BY_ID: dict[str, MissionTemplate] = {item.template_id: item for item in _TEMPLATES}


def templates() -> tuple[MissionTemplate, ...]:
    """Every template this build ships, in id order."""
    return tuple(sorted(_TEMPLATES, key=lambda item: item.template_id))


def template(template_id: str) -> MissionTemplate | None:
    return _BY_ID.get(template_id)


def describe(template: MissionTemplate) -> dict[str, Any]:
    """A template as a client reads it, before choosing parameters."""
    return {
        "template": template.template_id,
        "version": template.version,
        "title": template.title,
        "summary": template.summary,
        "contract": template.contract,
        "recovery": template.recovery,
        "max_repairs": template.max_repairs,
        "tags": list(template.tags),
        "parameters": [
            {
                "name": item.name,
                "description": item.description,
                "kind": item.kind,
                "required": item.required,
            }
            for item in template.parameters
        ],
    }


#: Recovery policies in increasing order of how much a mission may do on its own. A
#: request may pick a lower one than the template offers; nothing may pick a higher one.
_RECOVERY_RANK = {
    "observe_only": 0,
    "notify_only": 1,
    "propose_repair": 2,
    "approval_required": 3,
    "preauthorized_bounded_repair": 4,
}


def lower_recovery(template_recovery: str, requested: str) -> str:
    """Apply a request's own recovery choice when it lowers the template's.

    A person may always ask for *less* autonomy than a template offers — that is a safe
    direction and needs no further check. Asking for more is refused, not clamped: a
    silent clamp would produce a mission that does less than the request said while
    reporting that the request was accepted.
    """
    if requested not in _RECOVERY_RANK:
        raise TemplateError(f"unknown recovery policy {requested!r}")
    if _RECOVERY_RANK[requested] > _RECOVERY_RANK.get(template_recovery, 0):
        raise TemplateError(
            f"{template_recovery!r} is the most this template grants; a request cannot "
            f"raise it to {requested!r}"
        )
    return requested


__all__ = [
    "OBSERVABLE_CONTRACTS",
    "MissionTemplate",
    "TemplateError",
    "TemplateParameter",
    "compile_template",
    "describe",
    "lower_recovery",
    "template",
    "templates",
]