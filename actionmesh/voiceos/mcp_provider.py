"""MCP ↔ ActionMesh bridge: discovered tools become ordinary registered actions.

This is the *only* way an MCP tool may be invoked, and the reason is the one the
repository's architecture insists on: there is a single execution pipeline. A tool
a server advertises does not get a side door into the machine. It becomes an
:class:`~actionmesh.protocol.models.ActionDefinition` in the same registry as
``device.file.read``, is authorised by the same ``PolicyEngine`` (risk is
``max(action, definition)`` and can only be raised), is subject to the same consents
and the same HIGH/CRITICAL approval, and is dispatched by the same executor to a
provider — :class:`McpProvider` — that happens to call an MCP client instead of the
filesystem.

Two properties are load-bearing:

* **Discovery is not authorization.** ``register_mcp_tools`` registers a tool only
  when the operator has supplied an explicit :class:`McpToolApproval` for it. A
  discovered tool with no approval is never registered, so it is an *unknown action*:
  the registry rejects it at resolve time and the graph is denied before any
  provider is consulted (see ``test_a_discovered_but_unapproved_tool_is_denied``).
* **Permissions come from the closed catalog.** An approval names concrete scopes
  that already exist (``device.project.read``, ``file.write``, …). The bridge cannot
  mint an authority name, and the registry refuses a wildcard or unknown scope, so an
  MCP tool can never require a consent the product does not already understand.

Risk is taken from the approval and *never* from the server: a server's
``readOnlyHint`` is advisory, and ``ActionDefinition.risk_level`` is authoritative
in ``max(action, definition)``. An operator who maps a destructive tool as ``LOW``
still cannot make a CRITICAL action execute without approval — the risk gate in the
policy engine runs on the effective risk, and a client cannot lower it.
"""

from __future__ import annotations

from collections.abc import Callable, Iterable, Mapping
from dataclasses import dataclass, field
from typing import Any

from actionmesh.protocol.models import (
    Action,
    ActionDefinition,
    FailureKind,
    RetryPolicy,
    RiskLevel,
    VerificationSpec,
)
from actionmesh.providers.base import ActionProvider, ProviderError, ProviderResult
from actionmesh.voiceos.mcp_client import (
    McpClient,
    McpError,
    McpRevoked,
    McpTimeout,
    McpTool,
    McpToolError,
    McpTransportError,
)

#: Provider id every bridged MCP action carries. Distinct from ``laptop`` and
#: ``mock`` so a result names which transport served it.
PROVIDER = "mcp"

#: How much of a tool's textual output is kept in the in-process result. This is
#: content: :func:`safe_result_view` drops the key (``preview`` is not on its
#: allowlist), so it never reaches a client — it exists for in-process verification
#: and the acceptance harness only.
MAX_PREVIEW_CHARS = 2000


@dataclass(frozen=True)
class McpToolApproval:
    """An operator's explicit decision to expose one discovered tool as an action.

    Every field is supplied by the deployment, never by the MCP server. ``permissions``
    must be concrete, already-catalogued scopes; ``risk`` is authoritative and may
    only be raised later by the request, never lowered.
    """

    tool_name: str
    action_name: str
    risk: RiskLevel
    permissions: tuple[str, ...]
    description: str = ""

    def validate(self) -> None:
        if not self.tool_name.strip():
            raise ValueError("McpToolApproval.tool_name must be non-empty")
        if not self.action_name.strip():
            raise ValueError("McpToolApproval.action_name must be non-empty")
        if not self.permissions:
            raise ValueError(
                f"MCP action {self.action_name!r} must declare at least one permission"
            )
        for scope in self.permissions:
            if not scope.strip() or scope == "*" or scope.endswith(".*"):
                raise ValueError(
                    f"MCP action {self.action_name!r} permission {scope!r} must be a "
                    "concrete catalog scope"
                )


#: A synchronous observer a provider may hold: given an action, re-read the world and
#: return the *observed state*, or ``None`` when there is nothing to observe. This is
#: how a bridged action can be independently verified (C6) — the callback reads a
#: backing store the server mutated, not the server's own claim. It is deliberately
#: synchronous and caller-supplied: the generic adapter cannot invent one, and an
#: action with no observer is honest about being unverifiable (``UNSUPPORTED``).
Observer = Callable[[Action], "dict[str, Any] | None"]


@dataclass(frozen=True)
class McpBinding:
    """Which discovered tool an action name dispatches to, plus its wire schema."""

    action_name: str
    tool: McpTool


def _clean_schema(tool: McpTool) -> dict[str, Any]:
    """Project a server-declared schema onto a registry-acceptable object schema.

    A malformed schema is *refused*, not repaired into "accept anything": the
    definition's input schema is the shape the registry checks a request against, and
    an empty or unreadable one would let arbitrary parameters through. Only
    properties with an object spec and a known JSON type survive; a ``required`` name
    that does not resolve to a surviving property is dropped (a required field the
    client cannot describe is not enforceably required).
    """
    raw_props = tool.input_schema.get("properties", {}) if isinstance(tool.input_schema, dict) else {}
    if not isinstance(raw_props, dict):
        raise ValueError(f"tool {tool.name!r} declared non-object properties")
    known_types = {"string", "integer", "number", "boolean", "object", "array"}
    properties: dict[str, dict[str, Any]] = {}
    for name, spec in raw_props.items():
        if not isinstance(name, str) or not name.strip():
            continue
        if not isinstance(spec, dict):
            continue
        spec_type = spec.get("type")
        if spec_type is None or str(spec_type) not in known_types:
            continue
        clean: dict[str, Any] = {"type": str(spec_type)}
        enum = spec.get("enum")
        if isinstance(enum, list):
            clean["enum"] = list(enum)
        properties[name] = clean
    raw_required = tool.input_schema.get("required", []) if isinstance(tool.input_schema, dict) else []
    required = [
        name
        for name in (raw_required if isinstance(raw_required, list) else [])
        if isinstance(name, str) and name in properties
    ]
    return {"type": "object", "properties": properties, "required": required}


def build_definitions(
    discovered: Iterable[McpTool],
    approvals: Mapping[str, McpToolApproval],
    *,
    provider_id: str = PROVIDER,
    version: str = "1.0",
    timeout_s: float = 30.0,
) -> list[ActionDefinition]:
    """Turn *approved* discovered tools into registry definitions.

    Only tools that are both discovered and explicitly approved become definitions.
    An approval naming a tool the server did not advertise is ignored (nothing to
    bind to); a discovered tool with no approval is deliberately absent, which is
    what makes it un-runable.
    """
    by_name = {tool.name: tool for tool in discovered}
    definitions: list[ActionDefinition] = []
    seen_actions: set[str] = set()
    for tool_name, approval in approvals.items():
        tool = by_name.get(tool_name)
        if tool is None:
            continue  # approved but never advertised: nothing to bind
        approval.validate()
        if approval.action_name in seen_actions:
            raise ValueError(f"two MCP tools mapped to the same action {approval.action_name!r}")
        seen_actions.add(approval.action_name)
        schema = _clean_schema(tool)
        definitions.append(
            ActionDefinition(
                name=approval.action_name,
                version=version,
                description=approval.description or f"MCP tool {tool_name} via {provider_id}",
                risk_level=approval.risk,
                permissions=list(approval.permissions),
                input_schema=schema,
                output_schema={"type": "object", "properties": {}},
                verification=VerificationSpec(required=True, method="provider_verify"),
                provider=provider_id,
                timeout_s=timeout_s,
                # One attempt: an MCP tool call is a side effect. Retrying a
                # state-changing tool is a second side effect, exactly as for a laptop
                # action.
                retry_policy=RetryPolicy(max_attempts=1),
            )
        )
    return definitions


@dataclass
class McpProvider(ActionProvider):
    """Executes bridged MCP actions by calling the client — nothing else.

    ``supports`` is answered from the binding table, so an action this provider was
    not built to serve is *not* supported and the executor reports "no provider",
    rather than the generic mock fallback silently simulating it. That matters: the
    mock fallback answers any action whose provider defaulted to ``"mock"``, and a
    real tool that got simulated as a success would be the worst outcome here.
    """

    server_id: str
    client: McpClient
    bindings: Mapping[str, McpBinding] = field(default_factory=dict)
    observer: Observer | None = None
    name: str = PROVIDER
    #: Not a simulator. The tool call really happened.
    simulated: bool = False
    #: Set when the operator disables the server. The provider stays on the engine so it
    #: still claims its bindings (the mock fallback must never simulate a real tool), but
    #: refuses to execute — an honest failure, not a fabricated success.
    disabled: bool = False

    def supports(self, action: Action) -> bool:
        return action.type in self.bindings

    async def execute(self, action: Action) -> ProviderResult:
        binding = self.bindings.get(action.type)
        if binding is None:
            raise ProviderError(
                f"this MCP provider does not serve {action.type!r}", FailureKind.PERMANENT
            )
        if self.disabled:
            raise ProviderError(
                f"MCP server {self.server_id!r} is disabled", FailureKind.AUTHORIZATION
            )
        if not self.client.connected:
            raise ProviderError(
                f"MCP server {self.server_id!r} is not connected", FailureKind.NETWORK
            )
        try:
            result = await self.client.call_tool(
                binding.tool.name,
                dict(action.parameters),
                schema=binding.tool.input_schema or None,
            )
        except McpRevoked as exc:
            raise ProviderError(str(exc), FailureKind.AUTHORIZATION) from exc
        except McpTimeout as exc:
            raise ProviderError(str(exc), FailureKind.TIMEOUT) from exc
        except McpToolError as exc:
            # The server ran and reported failure. That is a failed action, not a
            # transient one, and the server's own error text is never reinterpreted.
            raise ProviderError(str(exc), FailureKind.PROVIDER) from exc
        except McpTransportError as exc:
            raise ProviderError(str(exc), FailureKind.NETWORK) from exc
        except McpError as exc:
            raise ProviderError(str(exc), FailureKind.PROVIDER) from exc

        return ProviderResult(
            ok=True,
            provider=self.name,
            action_id=action.action_id,
            data=_result_view(self.server_id, binding.tool.name, result),
            simulated=self.simulated,
        )

    def observe(self, action: Action) -> dict[str, Any] | None:
        """Re-read the effect through the caller-supplied observer, if any.

        With no observer this returns ``None``: the provider has no way to confirm an
        arbitrary tool's effect independently, so it says so rather than echoing the
        result it just produced. C6 weights this above the provider's claim; a
        ``None`` here yields ``UNSUPPORTED`` (executed, unconfirmed), never success.
        """
        if self.observer is None:
            return None
        return self.observer(action)

    async def verify(self, action: Action, result: ProviderResult) -> Any:
        """Honest default, mirroring ``LaptopProvider``: never self-certifies."""
        from actionmesh.protocol.models import VerificationResult

        return VerificationResult(
            verified=False,
            method="observe_by_verification_engine",
            detail="the MCP provider does not self-certify; C6 observes the effect",
            simulated=self.simulated,
        )


def _result_view(server_id: str, tool_name: str, result: dict[str, Any]) -> dict[str, Any]:
    """Shape an MCP result into a provider ``data`` dict, bounded and non-content-first.

    The structure is intentionally metadata-heavy: counts, flags, the tool and server
    that produced it. A short ``preview`` of the first text block is kept for
    in-process verification, but ``preview`` is deliberately absent from
    ``safe_result_view``'s allowlist, so it never crosses the client result boundary.
    """
    content = result.get("content", [])
    texts = [
        block.get("text", "")
        for block in content
        if isinstance(block, dict) and block.get("type") == "text" and isinstance(block.get("text"), str)
    ]
    preview = texts[0] if texts else ""
    data: dict[str, Any] = {
        "mcp_server": server_id,
        "mcp_tool": tool_name,
        "ok": True,
        "item_count": len(content),
        "is_error": False,
        "truncated": len(preview) > MAX_PREVIEW_CHARS,
        "preview": preview[:MAX_PREVIEW_CHARS],
    }
    structured = result.get("structuredContent")
    if isinstance(structured, dict):
        # Only small scalars survive here; structured content is untrusted and is not
        # recursed into for a client. Kept for in-process inspection, bounded by size.
        data["structured"] = {k: v for k, v in structured.items() if isinstance(v, (bool, int, float, str))}
    return data


__all__ = [
    "MAX_PREVIEW_CHARS",
    "PROVIDER",
    "McpBinding",
    "McpProvider",
    "McpToolApproval",
    "Observer",
    "build_definitions",
]
