"""Wire MCP servers into the one execution pipeline — nothing else.

This module is the glue between a *configured* stdio MCP server and the product:

* it validates and stores a server's launch command (:class:`McpServerStore`);
* it launches the child through the package's single spawn primitive
  (:func:`actionmesh.agent.runner.spawn_stdio`, guarded by
  :class:`~actionmesh.agent.commands.CommandPolicy`), and owns its lifecycle;
* it turns an operator's stored approval into a registered
  :class:`~actionmesh.protocol.models.ActionDefinition` and a
  :class:`~actionmesh.voiceos.mcp_provider.McpProvider` inserted on ``engine.providers``.

It does **not** execute anything by itself and it makes no authorization decision.
A tool it registers is dispatched exactly like ``device.file.read``: the registry
describes it, the :class:`~actionmesh.core.permissions.PolicyEngine` decides, the
consents and the HIGH/CRITICAL approval gate apply, and the executor calls the
provider. The provider is the only thing that calls :meth:`McpClient.call_tool`.

Risk and permissions come *only* from the operator's approval record. A server's own
``readOnlyHint`` is never consulted; a discovered tool with no approval is never
registered, so it stays an unknown action the registry rejects. The approval carries a
fingerprint of the tool's advertised contract: if a server later advertises a different
schema for the same tool, the stale approval no longer matches and the tool is no longer
bound, so it cannot be dispatched under the old decision.
"""

from __future__ import annotations

import asyncio
from dataclasses import dataclass, field
from typing import Any

from actionmesh.agent.commands import CommandDecision, CommandPolicy
from actionmesh.agent.runner import spawn_stdio
from actionmesh.core.permissions.catalog import is_concrete, is_known
from actionmesh.core.registry import ActionRegistry
from actionmesh.protocol.models import RiskLevel
from actionmesh.voiceos.mcp_client import McpClient, McpError, McpTool
from actionmesh.voiceos.mcp_provider import (
    PROVIDER,
    McpBinding,
    McpProvider,
    McpToolApproval,
    build_definitions,
)
from actionmesh.voiceos.mcp_store import (
    McpApprovalRecord,
    McpServerConfig,
    McpServerStore,
    McpStoreError,
    tool_fingerprint,
)


class McpConfigError(ValueError):
    """A configuration/approval request that fails closed."""


@dataclass
class _Live:
    """One open server: its client, the provider serving it, and the last discovery."""

    client: McpClient
    provider: McpProvider
    tools: list[McpTool] = field(default_factory=list)
    lock: asyncio.Lock = field(default_factory=asyncio.Lock)


class McpManager:
    """Owns MCP server lifecycle and registration on the shared engine."""

    def __init__(
        self,
        store: McpServerStore,
        *,
        command_policy: CommandPolicy,
        engine: Any,
    ) -> None:
        self.store = store
        self.command_policy = command_policy
        self.engine = engine
        self.registry: ActionRegistry = engine.registry
        self._live: dict[str, _Live] = {}
        self._lock = asyncio.Lock()

    # -- registration -----------------------------------------------------
    def register_server(
        self,
        *,
        command: str,
        arguments: list[str] | tuple[str, ...] = (),
        working_directory: str = "",
        server_id: str = "",
        now: float,
    ) -> McpServerConfig:
        """Validate a launch command against the laptop's boundary, then store it.

        Validation is the *capability* boundary, not authorization: the command must be
        an allowlisted executable run with an argv list (never a shell string) inside a
        directory this laptop may work in. A refused command is reported, never stored.
        """
        decision = self.command_policy.evaluate(
            command, list(arguments), working_directory=working_directory
        )
        if decision.refused:
            raise McpConfigError("; ".join(decision.reasons) or "command is not permitted")
        sid = (server_id or f"mcp-{abs(hash(command + repr(tuple(arguments)))) & 0xFFFFFF:06x}").strip()
        if self.store.get(sid) is not None:
            raise McpConfigError(f"mcp server {sid!r} already exists")
        config = McpServerConfig(
            server_id=sid,
            command=decision.executable or command,
            arguments=tuple(decision.arguments),
            working_directory=decision.working_directory,
            enabled=False,
            created_at=now,
            updated_at=now,
        )
        return self.store.add_server(config)

    def list_servers(self) -> list[McpServerConfig]:
        return self.store.list_servers()

    def list_approvals(self, server_id: str) -> list[McpApprovalRecord]:
        return self.store.approvals_for(server_id)

    # -- lifecycle --------------------------------------------------------
    def _decision_for(self, config: McpServerConfig) -> CommandDecision:
        decision = self.command_policy.evaluate(
            config.command, list(config.arguments), working_directory=config.working_directory
        )
        if decision.refused:
            raise McpConfigError("; ".join(decision.reasons) or "command is not permitted")
        return decision

    async def _open(self, config: McpServerConfig) -> _Live:
        """Launch a server and complete the handshake. Raises on any transport failure."""
        decision = self._decision_for(config)
        client = McpClient(
            config.server_id,
            spawn=lambda: spawn_stdio(decision),
        )
        await client.connect()
        tools = await client.list_tools()
        provider = McpProvider(server_id=config.server_id, client=client, bindings={})
        live = _Live(client=client, provider=provider, tools=tools)
        self._apply_approvals(config.server_id, live)
        return live

    def _apply_approvals(self, server_id: str, live: _Live) -> None:
        """Register only approvals whose recorded contract still matches discovery.

        A tool the server no longer advertises, or now advertises with a different
        schema, is deliberately left unbound: the stale decision does not authorize the
        changed tool, and the registry then has no servable action for it.
        """
        by_name = {tool.name: tool for tool in live.tools}
        bindings: dict[str, McpBinding] = {}
        for record in self.store.approvals_for(server_id):
            tool = by_name.get(record.tool_name)
            if tool is None:
                continue
            if tool_fingerprint(tool.name, tool.input_schema) != record.fingerprint:
                continue  # contract changed: the old approval does not apply
            approval = McpToolApproval(
                tool_name=record.tool_name,
                action_name=record.action_name,
                risk=RiskLevel(record.risk),
                permissions=tuple(record.permissions),
                description=record.description,
            )
            try:
                approval.validate()
                definitions = build_definitions([tool], {record.tool_name: approval})
            except ValueError:
                continue
            for definition in definitions:
                self._register_definition(definition)
            bindings[approval.action_name] = McpBinding(action_name=approval.action_name, tool=tool)
        live.provider.bindings = bindings

    def _register_definition(self, definition: Any) -> None:
        """Add a definition, tolerating an identical one already present."""
        if self.registry.has(definition.name):
            existing = self.registry.get(definition.name)
            if (existing.risk_level is definition.risk_level
                    and list(existing.permissions) == list(definition.permissions)):
                return  # same capability already registered; nothing to add
            raise McpConfigError(
                f"action {definition.name!r} is already registered with a different contract"
            )
        self.registry.register(definition)

    def _install_provider(self, live: _Live) -> None:
        """Put this server's provider ahead of the mock fallback, replacing any prior one."""
        providers = self.engine.providers
        prior = next(
            (p for p in providers if isinstance(p, McpProvider) and p.server_id == live.provider.server_id),
            None,
        )
        if prior is not None:
            providers.remove(prior)
        providers.insert(0, live.provider)

    def _disable_provider(self, server_id: str) -> None:
        """Mark a server's provider dead but leave it on the engine.

        Removing the provider would hand its actions to the generic mock fallback, which
        would *simulate* a success for a real tool that never ran — the worst outcome
        here. Keeping a provider that still claims the binding but refuses to execute
        makes the executor report an honest failure instead.
        """
        for provider in self.engine.providers:
            if isinstance(provider, McpProvider) and provider.server_id == server_id:
                provider.disabled = True

    async def enable(self, server_id: str, *, now: float) -> McpServerConfig:
        config = self.store.get(server_id)
        if config is None:
            raise McpStoreError(f"mcp server {server_id!r} does not exist")
        async with self._lock:
            existing = self._live.pop(server_id, None)
            if existing is not None:
                await self._close_live(existing)
            live = await self._open(config)
            self._live[server_id] = live
            self._install_provider(live)
        return self.store.set_enabled(server_id, True, now=now) or config

    async def disable(self, server_id: str, *, now: float) -> McpServerConfig | None:
        # Close the live connection (so no further tool can be called) and mark the
        # provider disabled — but leave it on the engine, so its actions are refused with
        # an honest failure instead of being re-routed to the mock simulator.
        async with self._lock:
            live = self._live.pop(server_id, None)
            if live is not None:
                await self._close_live(live)
            self._disable_provider(server_id)
        return self.store.set_enabled(server_id, False, now=now)

    async def _close_live(self, live: _Live) -> None:
        await live.client.close()

    async def connect_enabled(self) -> None:
        """Reopen every server the operator left enabled (called at startup)."""
        for config in self.store.list_servers():
            if not config.enabled:
                continue
            try:
                async with self._lock:
                    live = await self._open(config)
                    self._live[config.server_id] = live
                    self._install_provider(live)
            except (McpError, McpConfigError, OSError):
                # A server that will not start is a degraded capability, not a failed
                # boot: its health reports the reason and the rest of the product runs.
                continue

    async def discover(self, server_id: str) -> list[McpTool]:
        """Discover tools over a live connection, opening one if the server is not up."""
        live = self._live.get(server_id)
        if live is None:
            if self.store.get(server_id) is None:
                raise McpStoreError(f"mcp server {server_id!r} does not exist")
            async with self._lock:
                live = await self._open(self.store.get(server_id))  # type: ignore[arg-type]
                self._live[server_id] = live
        assert live is not None
        async with live.lock:
            live.tools = await live.client.list_tools()
        return list(live.tools)

    # -- approval ---------------------------------------------------------
    async def approve_tool(
        self,
        server_id: str,
        tool_name: str,
        *,
        action_name: str,
        risk: RiskLevel,
        permissions: list[str] | tuple[str, ...],
        description: str = "",
        now: float,
    ) -> dict[str, Any]:
        """Register one discovered tool as an action, with the operator's own risk/scopes.

        The server's advertised risk is never read. The scopes must be concrete catalog
        names; a wildcard or unknown scope is refused, so a tool cannot require a consent
        the product does not already understand. The definition is registered and a
        binding added to the server's live provider, so the *existing* pipeline can run
        it — this method authorizes nothing and executes nothing.
        """
        if not isinstance(action_name, str) or not action_name.strip():
            raise McpConfigError("action_name is required")
        if not permissions:
            raise McpConfigError("at least one concrete permission is required")
        for scope in permissions:
            if not isinstance(scope, str) or not is_known(scope) or not is_concrete(scope):
                raise McpConfigError(
                    f"permission {scope!r} is not a concrete catalog scope"
                )
        approval = McpToolApproval(
            tool_name=tool_name,
            action_name=action_name.strip(),
            risk=risk,
            permissions=tuple(permissions),
            description=description,
        )
        approval.validate()

        tools = await self.discover(server_id)
        by_name = {tool.name: tool for tool in tools}
        tool = by_name.get(tool_name)
        if tool is None:
            raise McpConfigError(f"server {server_id!r} advertises no tool {tool_name!r}")
        definition = build_definitions([tool], {tool_name: approval})[0]
        self._register_definition(definition)

        live = self._live.get(server_id)
        config = self.store.get(server_id)
        if live is not None and config is not None and config.enabled and not live.provider.disabled:
            async with live.lock:
                bindings = dict(live.provider.bindings)
                bindings[approval.action_name] = McpBinding(
                    action_name=approval.action_name, tool=tool
                )
                live.provider.bindings = bindings
            self._install_provider(live)
        # With no live (or a disabled) server the definition is still registered; enable()
        # binds it from the stored approval when the server next starts, so approving a
        # tool never silently reactivates a server the operator disabled.

        fingerprint = tool_fingerprint(tool.name, tool.input_schema)
        self.store.save_approval(
            McpApprovalRecord(
                server_id=server_id,
                tool_name=tool_name,
                action_name=approval.action_name,
                risk=approval.risk.value,
                permissions=approval.permissions,
                description=approval.description,
                fingerprint=fingerprint,
                approved_at=now,
            )
        )
        return {
            "tool": tool_name,
            "action_name": approval.action_name,
            "risk": approval.risk.value,
            "permissions": list(approval.permissions),
            "fingerprint": fingerprint,
            "input_schema": definition.input_schema,
        }

    # -- health -----------------------------------------------------------
    def health(self, server_id: str) -> dict[str, Any]:
        config = self.store.get(server_id)
        if config is None:
            raise McpStoreError(f"mcp server {server_id!r} does not exist")
        live = self._live.get(server_id)
        approvals = self.store.approvals_for(server_id)
        discovered = {tool.name: tool for tool in (live.tools if live else [])}
        stale = [
            record.tool_name
            for record in approvals
            if record.tool_name in discovered
            and tool_fingerprint(discovered[record.tool_name].name, discovered[record.tool_name].input_schema)
            != record.fingerprint
        ]
        return {
            **config.as_dict(),
            "connected": bool(live and live.client.connected),
            "server_info": live.client.server_info if live else {},
            "tool_count": len(discovered),
            "approvals": [record.as_dict() for record in approvals],
            "stale_approvals": stale,
        }

    def tools_view(self, server_id: str, tools: list[McpTool]) -> list[dict[str, Any]]:
        approved = {record.tool_name: record for record in self.store.approvals_for(server_id)}
        out: list[dict[str, Any]] = []
        for tool in tools:
            record = approved.get(tool.name)
            fingerprint = tool_fingerprint(tool.name, tool.input_schema)
            out.append(
                {
                    "name": tool.name,
                    "description": tool.description,
                    "input_schema": tool.input_schema,
                    "read_only_hint": tool.read_only_hint,
                    "fingerprint": fingerprint,
                    "approved": bool(record and record.fingerprint == fingerprint),
                    "action_name": record.action_name if record else None,
                    "stale": bool(record and record.fingerprint != fingerprint),
                }
            )
        return out

    async def close(self) -> None:
        async with self._lock:
            for live in list(self._live.values()):
                await self._close_live(live)
            self._live.clear()


__all__ = ["PROVIDER", "McpConfigError", "McpManager"]
