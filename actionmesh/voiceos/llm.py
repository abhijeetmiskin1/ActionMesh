"""The LLM seam: configurable, validated, and honest about what is wired up.

The product story needs a reasoning layer that can be swapped between providers without
touching ActionMesh. The *security* story needs the same thing from the other side: a
model's output must be treated as untrusted input no matter which vendor produced it.
Both are satisfied here — a provider returns action types and parameters, those are
checked against the registry, and anything else it invented is dropped with a note
rather than executed.

What this build actually wires
------------------------------

Three providers, all real:

* **Anthropic**, through its official Messages endpoint, via the single reviewed
  transport in :mod:`actionmesh.voiceos.transport`. The credential is read from the
  environment (``ACTIONMESH_VOICEOS_LLM_API_KEY``, falling back to the conventional
  ``ANTHROPIC_API_KEY``); it is never written to a config file, never logged, and never
  returned to a client.
* **desktop** (C41), through :mod:`actionmesh.voiceos.model_bridge`. This process holds
  no credential at all: the Electron main process keeps the key in the OS keyring and
  makes the call, and VoiceOS asks it over a private Unix socket authorised by a
  per-launch token. What comes back is the model's answer and nothing else — the token
  authorises "talk to this socket", not "use this key". The bridge remains the route
  to the desktop app's ``openai`` and ``gemini`` providers.
* **openai_compatible**, through a direct OpenAI chat-completions call whose
  destination the operator must name explicitly in the environment
  (``ACTIONMESH_VOICEOS_OPENAI_COMPATIBLE_BASE_URL``). With that variable unset the
  transport refuses every destination. The destination is checked against **two
  separate trust models**: a literal loopback host (``127.0.0.1`` / ``localhost`` /
  ``::1``, an LM Studio / Ollama / llama.cpp runtime) may use plaintext http and is
  dialled by the local transport, which opens no proxy and follows no redirect;
  anything else must be one of ``transport.OFFICIAL_ENDPOINTS`` over verified
  https:443, so a remote compatible endpoint is refused until a security review names
  it — the remote allowlist is not widened by this field. The credential, if the local
  runtime requires one, is read only from ``ACTIONMESH_VOICEOS_OPENAI_COMPATIBLE_API_KEY``
  and is never logged or returned. The actual socket call is delegated to the one
  reviewed transport so this adapter adds a payload shape, not a second network client.

What crosses the wire is deliberately small and stated to the user:

* the user's own request text, which the model cannot answer without;
* the **names and one-line descriptions** of the actions this deployment registers.

It does not receive logs, file contents, process output, device inventory or any other
observation. Those are collected by ActionMesh *after* a plan exists, through authorized
capabilities, and an observation is only ever sent to a model by an explicit analysis
step the user can see — never as a side effect of planning.

What the model cannot do, regardless of what it says
----------------------------------------------------

:func:`validate_proposal` is the only door its answer comes through. It accepts action
types and parameters, drops any entry that asserts a risk level, permission, approval or
policy decision, and drops types the registry does not have. The plan that results is a
*proposal*; the executor re-resolves it and the policy engine decides. A model that has
been prompt-injected into "approving" its own action produces text that this module
throws away.

When something is not wired, it says so. A configured provider this build cannot reach
yields no proposal plus a stated reason, and that reason reaches the user's screen. A
half-wired integration that *looked* like it worked would be worse than none: the whole
product is built on the difference between what actually happened and what was claimed.
"""

from __future__ import annotations

import asyncio
import json
import os
import time
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass, field
from typing import Any, Protocol
from urllib.parse import urlparse

from actionmesh.agent.apps import MAC_APP_ACTION, MAC_APP_STATUS
from actionmesh.core.planner import Plan, Planner, ProposedAction
from actionmesh.core.registry import check_params
from actionmesh.protocol.models import ActionDefinition
from actionmesh.protocol.validate import ValidationError
from actionmesh.voiceos import model_bridge
from actionmesh.voiceos.model_bridge import BridgeConfig, BridgeError, BridgeUnavailable
from actionmesh.voiceos.transport import (
    TransportError,
    checked_endpoint,
    local_endpoint_is_loopback,
    post_json,
    post_json_local,
)

ENV_PROVIDER = "ACTIONMESH_VOICEOS_LLM_PROVIDER"
ENV_MODEL = "ACTIONMESH_VOICEOS_LLM_MODEL"
ENV_TIMEOUT_S = "ACTIONMESH_VOICEOS_LLM_TIMEOUT_S"
ENV_MAX_TOKENS = "ACTIONMESH_VOICEOS_LLM_MAX_TOKENS"

#: The credential. An environment variable, never a file this module writes, never a
#: value this module echoes.
ENV_API_KEY = "ACTIONMESH_VOICEOS_LLM_API_KEY"

#: The conventional variable the official SDK documents, accepted as a fallback so an
#: operator who already exports it does not have to duplicate a secret.
ENV_API_KEY_FALLBACK = "ANTHROPIC_API_KEY"

#: The C41 desktop bridge. These name a *socket* and the per-launch capability that
#: authorises one conversation with it — never a model credential. The Electron main
#: process holds the key; the Python process only ever learns where to ask.
ENV_BRIDGE_SOCKET = "ACTIONMESH_PROVIDER_BRIDGE_SOCKET"
ENV_BRIDGE_TOKEN = "ACTIONMESH_PROVIDER_BRIDGE_TOKEN"

#: The one official endpoint this build calls. It also has to appear in
#: ``transport.OFFICIAL_ENDPOINTS``, which is the closed list the transport dials.
ANTHROPIC_ENDPOINT = "https://api.anthropic.com/v1/messages"
ANTHROPIC_VERSION = "2023-06-01"

#: Used when the operator names a provider but not a model. Overridable with
#: ``ENV_MODEL``; there is no hidden fallback chain of deprecated model names.
DEFAULT_MODEL = "claude-sonnet-5-5"

#: The operator's explicit opt-in for the direct OpenAI-compatible transport: the API
#: base URL of the server to dial, e.g. ``http://127.0.0.1:1234/v1`` for a local LM
#: Studio runtime. Unset means the transport dials nothing — the same closed default
#: the Anthropic endpoint gets from ``transport.OFFICIAL_ENDPOINTS``.
ENV_OPENAI_COMPATIBLE_BASE_URL = "ACTIONMESH_VOICEOS_OPENAI_COMPATIBLE_BASE_URL"

#: Optional credential for a compatible server that requires one. A local runtime
#: usually accepts any (or no) key; the value is read from the environment only, never
#: logged, and never placed in a payload or a returned message.
ENV_OPENAI_COMPATIBLE_API_KEY = "ACTIONMESH_VOICEOS_OPENAI_COMPATIBLE_API_KEY"

#: The chat path an OpenAI-compatible base URL is extended with.
CHAT_COMPLETIONS_PATH = "chat/completions"

#: Hosts whose endpoint is this machine. A local runtime (LM Studio, Ollama, llama.cpp)
#: may speak plaintext http on an arbitrary port; nothing else may.
_LOOPBACK_HOSTS: frozenset[str] = frozenset({"localhost", "127.0.0.1", "::1"})

#: Provider names that :func:`build_provider` accepts.
#:
#: ``"anthropic"`` reaches the official Messages endpoint from this process,
#: with a key from the environment. ``"openai_compatible"`` reaches a server
#: the operator names explicitly in
#: ``ACTIONMESH_VOICEOS_OPENAI_COMPATIBLE_BASE_URL`` (a loopback LM Studio /
#: Ollama / llama.cpp runtime, or an https:443 gateway); unset, it dials
#: nothing. ``"desktop"`` is the bridge-routed name: the provider the bridge
#: picks comes from the desktop app's own settings and may be OpenAI, Gemini
#: or an OpenAI-compatible endpoint, but this process never sees the key or
#: the provider name. ``"openai"`` and ``"gemini"`` still have **no direct
#: Python transport**: their calls are made by the Electron main process in
#: ``desktop/app/providers.js`` and reached only over the C41 desktop bridge.
AVAILABLE_PROVIDERS: frozenset[str] = frozenset(
    {"anthropic", "desktop", "openai_compatible"}
)


class LlmError(ValueError):
    """A provider answered in a shape that must not be acted on."""


@dataclass(frozen=True)
class LlmConfig:
    provider: str = ""
    model: str = ""
    timeout_s: float = 12.0
    max_tokens: int = 1024

    @property
    def requested(self) -> bool:
        return bool(self.provider.strip())


def llm_config_from_env(environ: Mapping[str, str] | None = None) -> LlmConfig:
    env = os.environ if environ is None else environ
    raw_timeout = env.get(ENV_TIMEOUT_S, "")
    try:
        timeout_s = float(raw_timeout) if raw_timeout else 12.0
    except ValueError:
        # A garbage timeout is a configuration mistake, not a licence to wait forever.
        timeout_s = 12.0
    raw_tokens = env.get(ENV_MAX_TOKENS, "")
    try:
        max_tokens = int(raw_tokens) if raw_tokens else 1024
    except ValueError:
        max_tokens = 1024
    return LlmConfig(
        provider=(env.get(ENV_PROVIDER) or "").strip(),
        model=(env.get(ENV_MODEL) or "").strip(),
        timeout_s=max(0.5, min(timeout_s, 120.0)),
        max_tokens=max(64, min(max_tokens, 8192)),
    )


def api_key_from_env(environ: Mapping[str, str] | None = None) -> str:
    """The credential, or ``""``. Never raises, never logs, never returns a prefix."""
    env = os.environ if environ is None else environ
    for name in (ENV_API_KEY, ENV_API_KEY_FALLBACK):
        value = (env.get(name) or "").strip()
        if value:
            return value
    return ""


@dataclass(frozen=True)
class LlmProposal:
    """Validated proposals: action types the registry knows, and their parameters."""

    actions: tuple[tuple[str, dict[str, Any]], ...] = ()
    notes: tuple[str, ...] = ()


class LlmProvider(Protocol):
    """Structural interface: a request in, an untrusted proposal out, or nothing.

    ``name`` is declared as a read-only property on purpose. Both implementations are
    frozen dataclasses, so ``name`` cannot be assigned; declaring it settable here made
    neither of them satisfy the protocol, which mypy reported as an error at the one
    place that returns a provider.
    """

    @property
    def name(self) -> str: ...  # pragma: no cover - protocol

    def propose(self, request: str) -> Mapping[str, Any] | None:  # pragma: no cover - protocol
        ...


def validate_proposal(
    raw: Any, known_action: Callable[[str], bool]
) -> LlmProposal:
    """Strip a model answer down to what a proposal is allowed to be.

    Accepted shape: ``{"actions": [{"type": str, "parameters": {}}]}``. Anything else —
    a risk level, a permission, an approval decision, a policy rule — is dropped with a
    note, because the moment one of those fields is *honoured* the model has authorised
    itself.
    """
    if raw is None:
        return LlmProposal(notes=("provider returned nothing",))
    if not isinstance(raw, Mapping):
        raise LlmError("a proposal must be an object")
    actions = raw.get("actions")
    if not isinstance(actions, list):
        raise LlmError("proposal has no actions list")
    kept: list[tuple[str, dict[str, Any]]] = []
    notes: list[str] = []
    for entry in actions:
        if not isinstance(entry, Mapping):
            notes.append("dropped a malformed action entry")
            continue
        extra = set(entry) - {"type", "parameters"}
        if extra:
            # Refused whole. An entry that thinks it may state its own risk or grant is
            # exactly the shape a prompt-injected answer arrives in, and keeping the
            # "harmless" part of it would teach the next caller that those fields are
            # merely decorative.
            notes.append(
                f"dropped a proposal for {entry.get('type')!r} that asserted fields it does "
                f"not own: {sorted(extra)}"
            )
            continue
        action_type = entry.get("type")
        if not isinstance(action_type, str) or not action_type:
            notes.append("dropped an action with no type")
            continue
        if not known_action(action_type):
            notes.append(f"dropped unregistered action type {action_type!r}")
            continue
        parameters = entry.get("parameters") or {}
        if not isinstance(parameters, Mapping):
            notes.append(f"dropped non-object parameters for {action_type!r}")
            continue
        kept.append((action_type, dict(parameters)))
    return LlmProposal(actions=tuple(kept), notes=tuple(notes))

class RoutedProvider:
    """A provider wrapped so every call is routed before anything is transmitted.

    Routing belongs on the way *in*, not in each adapter: an adapter that forgot to
    ask would send content and only then discover it was not allowed to. Wrapping the
    provider means there is one place the decision is made and no call path can skip
    it -- including a provider added later.

    A refusal is a :class:`LlmError`, not an empty answer. The planner treats an error
    as "the model did not answer" and falls back with a note, so the user is told the
    model was not consulted rather than being shown a deterministic plan as though a
    model had produced it.
    """

    def __init__(
        self,
        inner: LlmProvider,
        switch: Any,
        *,
        privacy: str = "",
        endpoint: str = "",
        declared: str = "",
        provenance: Callable[[], tuple[str, str]] | None = None,
    ) -> None:
        self._inner = inner
        self._switch = switch
        #: Empty means "classify the request itself". A fixed class is only right for a
        #: caller that already knows what it is sending (a summary the user asked for,
        #: say); leaving it empty is the safe default because the classification then
        #: comes from the bytes that are actually about to be transmitted.
        self._privacy = privacy
        self._endpoint = endpoint
        self._declared = declared
        self._provenance = provenance

    @property
    def name(self) -> str:
        return self._inner.name

    def _where(self) -> tuple[str, str]:
        """The endpoint and provenance to classify *now*, at dispatch time.

        A static endpoint is right for a provider this process dials itself. It is
        wrong for the desktop bridge, whose real destination is whatever the shell has
        configured *at this moment* -- so the caller may supply a resolver and it is
        asked per call. A resolver that fails yields nothing, which classifies as an
        unknown upstream and is refused confidential content rather than assumed local.
        """
        if self._provenance is None:
            return self._endpoint, self._declared
        try:
            return self._provenance()
        except Exception:
            return "", ""

    def _classify(self, request: str) -> Any:
        from actionmesh.voiceos.trust_switch import Privacy, classify_request_text

        if self._privacy:
            return Privacy(self._privacy)
        return classify_request_text(request)

    def propose(self, request: str) -> Mapping[str, Any] | None:
        endpoint, declared = self._where()
        privacy = self._classify(request)
        decision = self._switch.route(
            configured=self._inner.name,
            privacy=privacy,
            endpoint=endpoint,
            declared=declared,
        )
        if not decision.allowed:
            raise LlmError(f"not sent: {decision.reason}")
        started = time.monotonic()
        try:
            # Hand the adapter the classification this was authorised *for*, so a
            # provider whose destination can change between the check and the call
            # (the desktop bridge, whose lane the user may switch live) can re-check
            # it. An adapter that ignores the argument is as safe as it was before;
            # one that honours it closes the gap.
            result = self._dispatch(request, decision.privacy)
        except Exception as exc:
            self._switch.report(
                self._inner.name, ok=False, latency_s=time.monotonic() - started,
                detail=f"{type(exc).__name__}: {exc}",
            )
            raise
        self._switch.report(
            self._inner.name,
            ok=True,
            latency_s=time.monotonic() - started,
            tokens=self._tokens(),
        )
        return result

    def _dispatch(self, request: str, privacy: Any) -> Mapping[str, Any] | None:
        """Call the adapter, telling it what was authorised when it can use that.

        ``DesktopProvider`` forwards to the Electron shell, so it is the one adapter
        that takes the classification. A direct adapter is a static destination this
        process dials itself; there is no lane to switch under it.
        """
        dispatch = getattr(self._inner, "propose_authorised", None)
        if callable(dispatch):
            return dispatch(request, privacy=str(getattr(privacy, "value", privacy)))
        return self._inner.propose(request)

    def _tokens(self) -> int | None:
        """What the provider said this call cost, or ``None`` when it said nothing.

        Read through the bridge's per-call slot only for the desktop provider: a direct
        adapter has no usage channel in this build, and inventing one from prompt
        length would turn an estimate into a measurement.
        """
        getter = getattr(self._inner, "last_usage", None)
        if callable(getter):
            try:
                return getter()
            except Exception:
                return None
        return None

def routed_provider(
    inner: LlmProvider,
    switch: Any,
    *,
    privacy: str = "",
    endpoint: str = "",
    declared: str = "",
    provenance: Callable[[], tuple[str, str]] | None = None,
) -> LlmProvider:
    """Wrap ``inner`` when a switch is available; otherwise return it unchanged.

    An embedding with no switch keeps working, and the absence is visible in the
    type: a caller that needs routing must supply one.
    """
    if switch is None:
        return inner
    return RoutedProvider(
        inner,
        switch,
        privacy=privacy,
        endpoint=endpoint,
        declared=declared,
        provenance=provenance,
    )



@dataclass
class UnwiredProvider:
    """A configured provider with no transport in this build. Says so, proposes nothing."""

    name: str
    model: str = ""

    @property
    def reason(self) -> str:
        return (
            f"provider {self.name!r} is configured, but this build has no approved "
            "outbound transport for it, so the deterministic planner answered this "
            "request instead"
        )

    def propose(self, request: str) -> Mapping[str, Any] | None:
        return None


# --------------------------------------------------------------------------------------
# Anthropic Messages API adapter
# --------------------------------------------------------------------------------------

#: name -> argument description for the one tool this adapter exposes. The model can
#: only answer by filling this in, which turns "please reply with JSON" (a request a
#: model may ignore) into a shape the API itself enforces.
PLAN_TOOL_NAME = "propose_plan"

_PLAN_TOOL: dict[str, Any] = {
    "name": PLAN_TOOL_NAME,
    "description": (
        "Propose the ActionMesh actions that carry out the request. Use only action "
        "types listed in the catalogue. You may not state a risk level, a permission, "
        "an approval or a policy decision; those belong to the system that receives "
        "this proposal. If no listed action fits, propose an empty list."
    ),
    "input_schema": {
        "type": "object",
        "properties": {
            "actions": {
                "type": "array",
                "description": "Ordered steps. Only registered action types.",
                "items": {
                    "type": "object",
                    "properties": {
                        "type": {"type": "string"},
                        "parameters": {
                            "type": "object",
                            "description": "Arguments for the action, from the request.",
                        },
                    },
                    "required": ["type", "parameters"],
                    "additionalProperties": False,
                },
            },
            "notes": {
                "type": "array",
                "items": {"type": "string"},
                "description": "Anything you could not map to a listed action.",
            },
        },
        "required": ["actions"],
        "additionalProperties": False,
    },
}

_SYSTEM_PROMPT = (
    "You turn a person's spoken request into actions on the computers ActionMesh "
    "registers. Answer only by calling the propose_plan tool. Do not explain, and do "
    "not invent action types. If the request names something no listed action can do, "
    "return an empty actions list and say so in notes. A file path parameter is "
    "relative to the workspace root: give 'notes.txt', never '/notes.txt' or "
    "'/workspace/notes.txt' -- a leading slash names the filesystem root, which is "
    "outside the workspace and is refused. Never put a file's contents in a path."
)


def _entry_parts(entry: Sequence[Any]) -> tuple[str, str, tuple[str, ...]]:
    """Normalise a catalogue entry to ``(name, description, required_keys)``.

    Entries are two-element ``(name, description)`` tuples for an action that needs no
    parameters, or three-element tuples that also carry the required parameter *names*.
    Only the names travel — never a type, an example value or a default — so a model can
    address the right key (``path``, not ``name``) without being handed a value to copy.
    """
    name = str(entry[0])
    description = str(entry[1]) if len(entry) > 1 else ""
    keys = tuple(str(k) for k in entry[2]) if len(entry) > 2 and entry[2] else ()
    return name, description, keys


def _catalogue_text(catalog: Sequence[Sequence[Any]]) -> str:
    """The registry as the model sees it: every registered action, one line each.

    Truncating the list is a silent capability loss, not a size optimisation. Forcing a
    real 68-action registry under a 60-line cap dropped `media.pause`/`media.next`/
    `media.volume` and the CRITICAL `booking.submit`/`order.place` -- and a live model
    then answered "pause the music" with nothing, "skip to the next song" with a file
    edit, and "book the flight to Tokyo" with `calendar.create`. A model can only select
    from what it is told about, so the whole registry travels. The cost is real but
    bounded: these are name-plus-description lines, and the description is already cut
    to 160 chars in ``build_catalogue``.
    """
    rows: list[str] = []
    for entry in catalog:
        name, description, keys = _entry_parts(entry)
        suffix = f" [requires: {', '.join(keys)}]" if keys else ""
        rows.append(f"- {name}{suffix} — {description}".rstrip(" —"))
    return "\n".join(rows) or "- (this deployment registers no actions)"


def _plan_user_text(catalog: Sequence[Sequence[Any]], request: str) -> str:
    """Everything a planning call is given: the request and the registry's names.

    Factored out so the direct adapter and the desktop bridge send byte-identical
    text. Two adapters that described the catalogue slightly differently would make
    "the model only picks from registered names" a claim about one of them.
    """
    return f"Request: {request}\n\nRegistered actions:\n{_catalogue_text(catalog)}"


@dataclass(frozen=True)
class AnthropicProvider:
    """One official Messages API call, through the reviewed transport.

    ``catalog`` supplies ``(action name, description)`` pairs and is called per request,
    so a plan is always proposed against the capabilities this deployment actually has.
    """

    name: str
    model: str
    api_key: str
    timeout_s: float = 12.0
    max_tokens: int = 1024
    catalog: Callable[[], Sequence[Sequence[Any]]] = lambda: ()

    def payload(self, request: str) -> dict[str, Any]:
        """The exact request body — a pure function, so what is sent is auditable."""
        return {
            "model": self.model or DEFAULT_MODEL,
            "max_tokens": self.max_tokens,
            "system": _SYSTEM_PROMPT,
            "tools": [_PLAN_TOOL],
            "tool_choice": {"type": "tool", "name": PLAN_TOOL_NAME},
            "messages": [
                {
                    "role": "user",
                    "content": _plan_user_text(self.catalog(), request),
                }
            ],
        }

    def propose(self, request: str) -> Mapping[str, Any] | None:
        """One blocking call. Refuses rather than answering on an unknown footing."""
        if not self.api_key:
            raise LlmError("no credential is configured for the model provider")
        try:
            answer = asyncio.run(
                post_json(
                    endpoint=ANTHROPIC_ENDPOINT,
                    headers={
                        "x-api-key": self.api_key,
                        # Pinned, not "latest": an interface that changes underneath a
                        # deployment is one whose validation story is not reproducible.
                        "anthropic-version": ANTHROPIC_VERSION,
                    },
                    payload=self.payload(request),
                    timeout_s=self.timeout_s,
                )
            )
        except TransportError as exc:
            # The transport's messages are already scrubbed of request contents.
            raise LlmError(str(exc)) from exc
        return _tool_input(answer)


def _tool_input(answer: Mapping[str, Any], *, tool_name: str = PLAN_TOOL_NAME) -> Mapping[str, Any]:
    """Pull the forced tool call's input out of a Messages API response.

    Only a ``tool_use`` block is accepted. A model that answered in prose despite being
    told otherwise is a malformed answer, not a proposal — and guessing at its JSON
    would be exactly the "looks like it worked" shorthand this module exists to avoid.
    """
    content = answer.get("content")
    if not isinstance(content, list):
        raise LlmError("the model response had no content")
    for block in content:
        if not isinstance(block, Mapping):
            continue
        if block.get("type") == "tool_use" and block.get("name") == tool_name:
            data = block.get("input")
            if isinstance(data, Mapping):
                return data
            raise LlmError(f"the model called the {tool_name} tool without an object")
    raise LlmError(f"the model answered without calling the {tool_name} tool")


# --------------------------------------------------------------------------------------
# OpenAI-compatible chat-completions adapter (direct, operator-opted-in endpoint)
# --------------------------------------------------------------------------------------
#
# Mirrors the Anthropic adapter's shape — one pure ``payload()`` describing exactly what
# is sent, one forced tool call whose input is the only accepted answer, the same
# ``LlmError`` vocabulary — but the destination is not a compiled-in constant. It is the
# base URL the operator names in ``ENV_OPENAI_COMPATIBLE_BASE_URL``; with that unset the
# transport refuses every destination, which is the closed-list default. A loopback URL
# is the local-runtime case (plaintext http is allowed there and nowhere else); every
# other URL must be https on port 443, matching the reviewed transport's own rule.
#
# The socket call itself is *not* written here. ``poster`` defaults to the one reviewed
# transport (:func:`actionmesh.voiceos.transport.post_json`), so this module stays the
# payload shape and not a second network client — the AST guard in
# ``tests/security/test_dangerous_primitives.py`` forbids this file from dialing. The
# poster is injectable (the same seam ``providers/openai_compatible.py`` uses) so the
# live acceptance script can drive a real loopback HTTP server without widening the
# package's outbound surface.

#: Builds the chat-completions tool schema the model must fill. The OpenAI tool format
#: differs from Anthropic's only in nesting the schema under ``function``.
_OPENAI_PLAN_TOOL: dict[str, Any] = {
    "type": "function",
    "function": {
        "name": PLAN_TOOL_NAME,
        "description": _PLAN_TOOL["description"],
        "parameters": _PLAN_TOOL["input_schema"],
    },
}


def openai_compatible_endpoint(base_url: str) -> str:
    """Validate an operator-supplied base URL and return its chat-completions URL.

    Pure and synchronous, so the rule is testable without a network and a rejected URL
    is never dialed. The destination splits into two trust models that never overlap:

    * **loopback** (``127.0.0.1`` / ``localhost`` / ``::1``) is the local-runtime case.
      :func:`~actionmesh.voiceos.transport.local_endpoint_is_loopback` decides it — an
      exact host match, no DNS — and the returned URL is dialled in plaintext by the
      local transport. Only a literal loopback host qualifies.
    * **anything else** must be one of :data:`transport.OFFICIAL_ENDPOINTS`, over
      verified https on port 443. :func:`~actionmesh.voiceos.transport.checked_endpoint`
      is the authority here, so the base URL cannot name a host the reviewed transport
      would refuse, and the remote allowlist is unchanged.

    Reuses :class:`~actionmesh.voiceos.transport.TransportError`'s vocabulary through
    :class:`LlmError` so callers see one error type.
    """
    raw = (base_url or "").strip()
    if not raw:
        raise LlmError(
            f"the OpenAI-compatible endpoint is not configured (set "
            f"{ENV_OPENAI_COMPATIBLE_BASE_URL})"
        )
    try:
        parsed = urlparse(raw)
    except ValueError as exc:
        raise LlmError("the OpenAI-compatible base URL is not a valid URL") from exc
    if parsed.username or parsed.password:
        raise LlmError("the OpenAI-compatible base URL must not carry credentials")
    if parsed.query or parsed.fragment:
        raise LlmError("the OpenAI-compatible base URL must be a plain URL")
    host = (parsed.hostname or "").strip().lower()
    if not host:
        raise LlmError("the OpenAI-compatible base URL has no host")

    if host in _LOOPBACK_HOSTS:
        # The local transport is the sole authority on whether this is a dialable
        # loopback endpoint; asking it here keeps the rule in one place rather than
        # re-deriving it from ``_LOOPBACK_HOSTS`` and drifting.
        if not local_endpoint_is_loopback(raw):
            # e.g. a missing port, userinfo already checked above, a bad scheme.
            if parsed.scheme not in ("http", "https"):
                raise LlmError("the OpenAI-compatible base URL must use http or https")
            raise LlmError(
                "the OpenAI-compatible base URL must name a loopback port "
                "(e.g. http://127.0.0.1:1234/v1)"
            )
        path = parsed.path.rstrip("/")
        port = parsed.port
        prefix = f"{parsed.scheme}://{host}:{port}" if port else f"{parsed.scheme}://{host}"
        return f"{prefix}{path}/{CHAT_COMPLETIONS_PATH}"

    if parsed.scheme != "https":
        raise LlmError(
            "the OpenAI-compatible base URL must use https unless it is on this machine"
        )
    path = parsed.path.rstrip("/") or ""
    candidate = f"https://{host}{path}/{CHAT_COMPLETIONS_PATH}"
    try:
        # The reviewed transport's closed list is the authority for remote hosts: a base
        # URL it would refuse over https:443 is refused here, at construction, so the
        # remote allowlist stays exactly what OFFICIAL_ENDPOINTS says it is.
        checked_endpoint(candidate)
    except TransportError as exc:
        raise LlmError(str(exc)) from exc
    return candidate


def openai_compatible_base_url(environ: Mapping[str, str] | None = None) -> str:
    """The operator's opted-in base URL, or ``""``. Never raises."""
    env = os.environ if environ is None else environ
    return (env.get(ENV_OPENAI_COMPATIBLE_BASE_URL) or "").strip()


def openai_compatible_key_from_env(environ: Mapping[str, str] | None = None) -> str:
    """The optional compatible-server credential, or ``""``. Never logs, never prefixes."""
    env = os.environ if environ is None else environ
    return (env.get(ENV_OPENAI_COMPATIBLE_API_KEY) or "").strip()


def _openai_tool_input(answer: Mapping[str, Any], *, tool_name: str = PLAN_TOOL_NAME) -> Mapping[str, Any]:
    """Pull the forced tool call's arguments out of a chat-completions response.

    OpenAI-compatible servers return ``choices[0].message.tool_calls[]`` where each
    call's ``function.arguments`` is a **JSON string**. Only the named tool is accepted;
    a model that answered in prose despite being told otherwise is a malformed answer,
    not a proposal — the same stance as :func:`_tool_input` for Anthropic.
    """
    choices = answer.get("choices")
    if not isinstance(choices, list) or not choices:
        raise LlmError("the model response had no choices")
    first = choices[0]
    if not isinstance(first, Mapping):
        raise LlmError("the model response choice was not an object")
    message = first.get("message")
    if not isinstance(message, Mapping):
        raise LlmError("the model response had no message")
    calls = message.get("tool_calls")
    if not isinstance(calls, list):
        raise LlmError(f"the model answered without calling the {tool_name} tool")
    for call in calls:
        if not isinstance(call, Mapping):
            continue
        function = call.get("function")
        if not isinstance(function, Mapping) or function.get("name") != tool_name:
            continue
        arguments = function.get("arguments")
        if not isinstance(arguments, str):
            raise LlmError(f"the model called the {tool_name} tool without arguments text")
        try:
            data = json.loads(arguments)
        except (json.JSONDecodeError, ValueError) as exc:
            # The model's own text is not echoed: it can be arbitrarily long and may
            # quote the request. The fact that it was not JSON is the finding.
            raise LlmError(f"the {tool_name} tool arguments were not valid JSON") from exc
        if not isinstance(data, Mapping):
            raise LlmError(f"the model called the {tool_name} tool with a non-object")
        return data
    raise LlmError(f"the model answered without calling the {tool_name} tool")


#: A poster takes the endpoint, safe headers, JSON payload, and a timeout, and returns
#: the decoded JSON object — the exact shape of :func:`transport.post_json` once the
#: coroutine is awaited. Injecting one is a test/live-acceptance seam; production uses
#: the reviewed transport.
Poster = Callable[..., Mapping[str, Any]]


@dataclass(frozen=True)
class OpenAICompatibleProvider:
    """One OpenAI-compatible chat-completions call, to an operator-named endpoint.

    ``catalog`` is called per request, like the other adapters, so a plan is proposed
    against the capabilities this deployment actually has. ``base_url`` is required —
    the operator's explicit opt-in — and ``api_key`` is optional (a local runtime often
    needs none). ``poster`` defaults to the reviewed transport; when ``None`` it is
    resolved per call, so a test can inject one without rebuilding the dataclass.
    """

    name: str
    model: str
    base_url: str
    api_key: str = ""
    timeout_s: float = 12.0
    max_tokens: int = 1024
    catalog: Callable[[], Sequence[Sequence[Any]]] = lambda: ()
    poster: Poster | None = None
    #: Tokens the last call reported, or ``None`` when the server said nothing. Read by
    #: :class:`RoutedProvider` for latency/usage reporting; not invented from length.
    _last_usage: int | None = field(default=None, compare=False, repr=False)

    def payload(self, request: str) -> dict[str, Any]:
        """The exact request body — pure, so what is sent is auditable in a test."""
        return {
            "model": self.model or DEFAULT_MODEL,
            "max_tokens": max(1, min(int(self.max_tokens), 8192)),
            "tools": [_OPENAI_PLAN_TOOL],
            # This shim (LM Studio) accepts string choices only, not the object form
            # ``{"type": "function", "function": {"name": ...}}`` that OpenAI itself
            # takes; ``"required"`` forces the call on every server that supports tools
            # and is the portable spelling. The extraction below still checks the name.
            "tool_choice": "required",
            "messages": [
                {"role": "system", "content": _SYSTEM_PROMPT},
                {"role": "user", "content": _plan_user_text(self.catalog(), request)},
            ],
        }

    def propose(self, request: str) -> Mapping[str, Any] | None:
        """One blocking call. Refuses rather than answering on an unknown footing."""
        endpoint = openai_compatible_endpoint(self.base_url)
        headers = {"content-type": "application/json"}
        if self.api_key:
            headers["authorization"] = f"Bearer {self.api_key}"
        body = self.payload(request)
        poster = self.poster or _transport_poster
        try:
            answer = _maybe_await(
                poster(endpoint=endpoint, headers=headers, payload=body, timeout_s=self.timeout_s)
            )
        except TransportError as exc:
            raise LlmError(str(exc)) from exc
        except LlmError:
            raise
        except Exception as exc:
            # A poster is a seam; a failure inside it must not echo a body that could
            # quote the request or the credential.
            raise LlmError(
                "the OpenAI-compatible endpoint could not be reached"
            ) from exc
        object.__setattr__(self, "_last_usage", _usage_total(answer))
        return _openai_tool_input(answer)

    def last_usage(self) -> int | None:
        """Total tokens the server reported for the last call, or ``None``."""
        return self._last_usage


def _transport_poster(
    *, endpoint: str, headers: Mapping[str, str], payload: Mapping[str, Any], timeout_s: float
) -> Mapping[str, Any]:
    """The production poster: the one reviewed transport, awaited to completion.

    Delegating here means this adapter never widens the package's outbound surface — it
    is a payload shape over :mod:`actionmesh.voiceos.transport`. The destination decides
    which reviewed entry point is used, and both fail closed on their own:

    * a **loopback** endpoint goes to :func:`~actionmesh.voiceos.transport.
      post_json_local`, which dials only ``127.0.0.1`` / ``localhost`` / ``::1``,
      directly (no proxy, no redirects), bounded in both directions;
    * **anything else** goes to :func:`~actionmesh.voiceos.transport.post_json`, whose
      ``OFFICIAL_ENDPOINTS`` closed list still names only the Anthropic Messages URL, so
      a remote compatible endpoint is refused (surfaced as ``LlmError``) until a security
      review adds it. That refusal is the honest default; the local path is separate
      precisely so a local runtime does not require widening the remote allowlist.
    """
    if local_endpoint_is_loopback(endpoint):
        return asyncio.run(
            post_json_local(
                endpoint=endpoint, headers=headers, payload=payload, timeout_s=timeout_s
            )
        )
    return asyncio.run(
        post_json(endpoint=endpoint, headers=headers, payload=payload, timeout_s=timeout_s)
    )


def _maybe_await(value: Any) -> Mapping[str, Any]:
    """Resolve a poster that may be a coroutine (the transport) or a plain mapping."""
    if asyncio.iscoroutine(value):
        return asyncio.run(value)
    return value


def _usage_total(answer: Mapping[str, Any]) -> int | None:
    """The server-reported ``usage.total_tokens``, or ``None`` when it said nothing.

    ``None`` rather than ``0``: a server that reports no usage is unknown, not free, and
    the mission budget treats the two differently.
    """
    usage = answer.get("usage")
    if not isinstance(usage, Mapping):
        return None
    total = usage.get("total_tokens")
    return int(total) if isinstance(total, int) and total >= 0 else None


# --------------------------------------------------------------------------------------
# Diagnosis adapter — the explicit analysis step
# --------------------------------------------------------------------------------------

#: The second tool, and the reason it is a *separate* tool rather than a mode of the
#: first: a plan is a proposal to act and a diagnosis is prose about something already
#: observed. Sharing one tool would let an explanation arrive carrying action steps,
#: which is the "the model explained it, so let us run it" shortcut this whole product
#: is built to refuse.
DIAGNOSE_TOOL_NAME = "diagnose"

_DIAGNOSE_TOOL: dict[str, Any] = {
    "name": DIAGNOSE_TOOL_NAME,
    "description": (
        "Explain what the supplied log excerpt shows. You are given only the excerpt "
        "and facts measured from it by another program. Do not claim to have inspected "
        "anything else. You may not propose, approve or authorise actions, and you may "
        "not state a risk level, permission, grant or policy decision; those belong to "
        "the system that will act on your explanation after a human approves. If the "
        "excerpt is insufficient, say what is missing in 'unanswered' rather than guessing."
    ),
    "input_schema": {
        "type": "object",
        "properties": {
            "finding": {
                "type": "string",
                "description": "What the excerpt shows. Quote the decisive line.",
            },
            "likely_cause": {
                "type": "string",
                "description": "The most likely cause, or empty if the excerpt cannot support one.",
            },
            "fixes": {
                "type": "array",
                "items": {"type": "string"},
                "description": (
                    "Concrete next steps a person could take, in order. Describe them; "
                    "do not assume any of them has been done."
                ),
            },
            "confidence": {"type": "string", "enum": ["low", "medium", "high"]},
            "unanswered": {
                "type": "string",
                "description": "What you could not determine from this excerpt.",
            },
        },
        "required": ["finding"],
        "additionalProperties": False,
    },
}

_DIAGNOSIS_SYSTEM_PROMPT = (
    "You explain log excerpts on a person's own computer. Answer only by calling the "
    "diagnose tool. The text you are given has already been redacted and is a bounded "
    "tail of one source; it may start midway through a line and is not the whole log. "
    "Do not invent anything you were not shown: no file contents, no configuration, no "
    "other process, no version. If the excerpt does not support a cause, say so and use "
    "'low' confidence. Describe fixes as instructions to a person, never as steps you "
    "have taken or will take."
)


@dataclass(frozen=True)
class AnalysisRequest:
    """Everything that may cross the wire for one diagnosis, assembled by the caller.

    The caller — not the model and not this module — decides what ``excerpt`` is; it is
    already redacted, already bounded, and is the *only* observation in the payload.
    Making this a value object means the exact bytes are inspectable in a test.

    ``privacy`` is the caller's classification of those bytes. It defaults to
    ``internal``: a diagnosis is a step the user asked for, on an excerpt already
    stripped of credential-shaped strings, so the caller has offered it to the
    configured provider — but it is still not something to publish. A caller holding
    something more sensitive says so, and then a remote analyst is refused.
    """

    question: str
    excerpt: str
    facts: str = ""
    computer: str = ""
    source: str = ""
    truncated: bool = False
    privacy: str = "internal"


def _diagnosis_user_text(request: AnalysisRequest) -> str:
    """Everything a diagnosis call is given — pure, so both adapters send one text.

    Only the caller-assembled :class:`AnalysisRequest` appears: an already-redacted,
    already-bounded excerpt, the facts another program measured from it, and where it
    came from. Factored out of :class:`AnthropicAnalyst` so the desktop bridge sends
    byte-identical content rather than a near-copy that drifted.
    """
    where = request.computer or "an unnamed computer"
    source = request.source or "a log the agent read"
    lines = [
        f"Request from the person: {request.question}",
        f"Computer: {where}",
        f"Source: {source}",
    ]
    if request.truncated:
        lines.append(
            "Note: this is the tail of a larger log; earlier lines were not read."
        )
    if request.facts:
        lines.append(f"Facts measured from the excerpt:\n{request.facts}")
    lines.append(f"Redacted excerpt:\n```\n{request.excerpt}\n```")
    return "\n\n".join(lines)


class AnalysisProvider(Protocol):
    """Structural interface: an observation in, an untrusted explanation out."""

    @property
    def name(self) -> str: ...  # pragma: no cover - protocol

    def explain(self, request: AnalysisRequest) -> Mapping[str, Any] | None:  # pragma: no cover
        ...


class RoutedAnalyst:
    """The analyst's counterpart to :class:`RoutedProvider`.

    Diagnosis is the second path an observation leaves this process by, and it must be
    gated by the same rule as planning — a gate on one call path and not the other
    would let the more sensitive content (a log excerpt) travel on the less-checked
    route. The classification comes from the request rather than the constructor,
    because it is a property of *those* bytes, not of the analyst.
    """

    def __init__(
        self,
        inner: AnalysisProvider,
        switch: Any,
        *,
        endpoint: str = "",
        declared: str = "",
        provenance: Callable[[], tuple[str, str]] | None = None,
    ) -> None:
        self._inner = inner
        self._switch = switch
        self._endpoint = endpoint
        self._declared = declared
        self._provenance = provenance

    @property
    def name(self) -> str:
        return self._inner.name

    def _where(self) -> tuple[str, str]:
        if self._provenance is None:
            return self._endpoint, self._declared
        try:
            return self._provenance()
        except Exception:
            return "", ""

    def explain(self, request: AnalysisRequest) -> Mapping[str, Any] | None:
        from actionmesh.voiceos.trust_switch import Privacy, classify_request_text

        endpoint, declared = self._where()
        # The request already states a privacy class, and the text may raise it (never
        # lower it): if the question asked to keep it local, an internal excerpt must
        # become local_only too.
        stated = Privacy(request.privacy)
        inferred = classify_request_text(request.question)
        from actionmesh.voiceos.trust_switch import rank

        privacy = inferred if rank(inferred) > rank(stated) else stated
        decision = self._switch.route(
            configured=self._inner.name,
            privacy=privacy,
            endpoint=endpoint,
            declared=declared,
        )
        if not decision.allowed:
            raise LlmError(f"not sent: {decision.reason}")
        started = time.monotonic()
        try:
            result = self._inner.explain(request)
        except Exception as exc:
            self._switch.report(
                self._inner.name, ok=False, latency_s=time.monotonic() - started,
                detail=f"{type(exc).__name__}: {exc}",
            )
            raise
        self._switch.report(
            self._inner.name, ok=True, latency_s=time.monotonic() - started
        )
        return result


@dataclass(frozen=True)
class AnthropicAnalyst:
    """One official Messages API call that can only return an explanation."""

    name: str
    model: str
    api_key: str
    timeout_s: float = 20.0
    max_tokens: int = 1024

    def payload(self, request: AnalysisRequest) -> dict[str, Any]:
        """The exact request body — pure, so what is sent is auditable in a test."""
        return {
            "model": self.model or DEFAULT_MODEL,
            "max_tokens": self.max_tokens,
            "system": _DIAGNOSIS_SYSTEM_PROMPT,
            "tools": [_DIAGNOSE_TOOL],
            "tool_choice": {"type": "tool", "name": DIAGNOSE_TOOL_NAME},
            "messages": [{"role": "user", "content": _diagnosis_user_text(request)}],
        }

    def explain(self, request: AnalysisRequest) -> Mapping[str, Any] | None:
        """One blocking call. Refuses rather than answering on an unknown footing."""
        if not self.api_key:
            raise LlmError("no credential is configured for the model provider")
        try:
            answer = asyncio.run(
                post_json(
                    endpoint=ANTHROPIC_ENDPOINT,
                    headers={
                        "x-api-key": self.api_key,
                        "anthropic-version": ANTHROPIC_VERSION,
                    },
                    payload=self.payload(request),
                    timeout_s=self.timeout_s,
                )
            )
        except TransportError as exc:
            raise LlmError(str(exc)) from exc
        return _tool_input(answer, tool_name=DIAGNOSE_TOOL_NAME)


@dataclass(frozen=True)
class OpenAICompatibleAnalyst:
    """One OpenAI-compatible chat-completions call that can only return an explanation.

    The diagnosis counterpart of :class:`OpenAICompatibleProvider`: same opt-in endpoint,
    same optional key, same injectable poster and ``last_usage``. The tool schema and the
    user text are the *shared* ones from the diagnosis section, so a compatible endpoint
    is asked for exactly what the Anthropic path asks for — one explanation, no actions.
    """

    name: str
    model: str
    base_url: str
    api_key: str = ""
    timeout_s: float = 20.0
    max_tokens: int = 1024
    poster: Poster | None = None
    _last_usage: int | None = field(default=None, compare=False, repr=False)

    def payload(self, request: AnalysisRequest) -> dict[str, Any]:
        """The exact request body — pure, so what is sent is auditable in a test."""
        return {
            "model": self.model or DEFAULT_MODEL,
            "max_tokens": max(1, min(int(self.max_tokens), 8192)),
            "tools": [
                {
                    "type": "function",
                    "function": {
                        "name": DIAGNOSE_TOOL_NAME,
                        "description": _DIAGNOSE_TOOL["description"],
                        "parameters": _DIAGNOSE_TOOL["input_schema"],
                    },
                }
            ],
            "tool_choice": "required",
            "messages": [
                {"role": "system", "content": _DIAGNOSIS_SYSTEM_PROMPT},
                {"role": "user", "content": _diagnosis_user_text(request)},
            ],
        }

    def explain(self, request: AnalysisRequest) -> Mapping[str, Any] | None:
        """One blocking call. Refuses rather than answering on an unknown footing."""
        endpoint = openai_compatible_endpoint(self.base_url)
        headers = {"content-type": "application/json"}
        if self.api_key:
            headers["authorization"] = f"Bearer {self.api_key}"
        body = self.payload(request)
        poster = self.poster or _transport_poster
        try:
            answer = _maybe_await(
                poster(endpoint=endpoint, headers=headers, payload=body, timeout_s=self.timeout_s)
            )
        except TransportError as exc:
            raise LlmError(str(exc)) from exc
        except LlmError:
            raise
        except Exception as exc:
            raise LlmError("the OpenAI-compatible endpoint could not be reached") from exc
        object.__setattr__(self, "_last_usage", _usage_total(answer))
        return _openai_tool_input(answer, tool_name=DIAGNOSE_TOOL_NAME)

    def last_usage(self) -> int | None:
        return self._last_usage


# --------------------------------------------------------------------------------------
# C41 — the desktop bridge adapters
# --------------------------------------------------------------------------------------
#
# The third and fourth adapters, and the two that never see a credential. The Electron
# main process holds the key, makes the HTTPS call itself, and answers over a Unix
# socket; these classes only describe the request and hand back what came back.
#
# The important property is what they *do not* do. `propose` returns the bridge's
# content mapping untouched — no filtering, no defaulting, no pre-validation. Every
# other adapter in this file is trusted to be a faithful reporter of the model's
# answer rather than a helpful editor of it, and this one has to be the same or
# `validate_proposal` would be policing different bytes depending on the provider.


def bridge_config_from_env(environ: Mapping[str, str] | None = None) -> BridgeConfig:
    """The bridge address, from the child's environment, or an unconfigured value.

    Both names are written by Electron main when it spawns the backend. A missing pair
    yields an empty :class:`BridgeConfig`, whose ``configured`` is ``False`` — that is
    how the builders tell "no bridge" from "a bridge that will fail".
    """
    env = os.environ if environ is None else environ
    return BridgeConfig(
        socket_path=(env.get(ENV_BRIDGE_SOCKET) or "").strip(),
        token=(env.get(ENV_BRIDGE_TOKEN) or "").strip(),
    )


def _bridge_failure(exc: BridgeError | BridgeUnavailable) -> LlmError:
    """Translate a bridge failure into the seam's own error, keeping the state text.

    The message is what arrives in a planner's fallback note, so it has to say enough
    for a person to act on — "missing_key" rather than "something went wrong" — while
    carrying nothing the bridge did not already make public. Neither exception's text
    contains the token; see :mod:`actionmesh.voiceos.model_bridge`.
    """
    if isinstance(exc, BridgeError):
        return LlmError(f"the desktop bridge reported {exc.state}: {exc.detail}".strip())
    return LlmError(str(exc))


def bridge_provenance(
    bridge: BridgeConfig, *, timeout_s: float = 2.0
) -> Callable[[], tuple[str, str]]:
    """A resolver that asks the shell where the next request would actually go.

    Called per request, not once at startup: the user can switch providers in Settings
    and the same bridge then forwards to a different upstream. Asking the shell is the
    only way to know *now* rather than what was configured when this process started.

    A bridge that cannot answer yields ``("", "")`` — an unknown upstream, which the
    switch refuses confidential content. It does not fall back to "probably local":
    the one case where guessing would be least costly is exactly the case where being
    wrong leaks the content.
    """

    def resolve() -> tuple[str, str]:
        if not bridge.configured:
            return "", ""
        try:
            frame = model_bridge.status(bridge, timeout_s=timeout_s)
        except (BridgeError, BridgeUnavailable):
            return "", ""
        provenance = frame.get("provenance")
        if not isinstance(provenance, Mapping):
            return "", ""
        return (
            str(provenance.get("endpoint", "") or ""),
            str(provenance.get("classification", "") or ""),
        )

    return resolve


@dataclass(frozen=True)
class DesktopProvider:
    """Planning through the desktop bridge: the key stays in Electron main.

    ``catalog`` is called per request, like :class:`AnthropicProvider`'s, so a proposal
    is always made against the capabilities this deployment currently has.
    """

    name: str
    bridge: BridgeConfig
    model: str = ""
    catalog: Callable[[], Sequence[Sequence[Any]]] = lambda: ()

    def propose(self, request: str) -> Mapping[str, Any] | None:
        """One blocking socket call. Returns the bridge's content **verbatim**.

        No shape checking happens here on purpose: the one validator downstream is
        :func:`validate_proposal`, and it can only be tested against the untrusted
        shape if every adapter passes that shape through unchanged.
        """
        return self.propose_authorised(request, privacy="")

    def propose_authorised(self, request: str, *, privacy: str = "") -> Mapping[str, Any] | None:
        """The same call, telling the shell what the content was classified as.

        The shell reads the lane live, so the provider it dispatches to may not be the
        one this request was authorised against. Sending the classification lets it
        refuse a switch that would carry confidential content somewhere new, which is
        the one check the peer cannot make itself.
        """
        try:
            return model_bridge.generate(
                self.bridge,
                purpose="plan",
                system=_SYSTEM_PROMPT,
                user=_plan_user_text(self.catalog(), request),
                authorised_privacy=privacy,
            )
        except (BridgeError, BridgeUnavailable) as exc:
            raise _bridge_failure(exc) from exc

    def last_usage(self) -> int | None:
        """Tokens the provider reported for the most recent call, or ``None``.

        Read from the bridge's per-call slot. A local runtime under an OpenAI shim
        often reports nothing, and that is ``None`` — not zero, which would tell a
        mission budget it had spent nothing.
        """
        usage = model_bridge.last_usage()
        if not isinstance(usage, Mapping):
            return None
        total = usage.get("total_tokens")
        return int(total) if isinstance(total, int) and total >= 0 else None


@dataclass(frozen=True)
class DesktopAnalyst:
    """Diagnosis through the desktop bridge — the same payload shape, same socket."""

    name: str
    bridge: BridgeConfig
    model: str = ""

    def explain(self, request: AnalysisRequest) -> Mapping[str, Any] | None:
        """One blocking socket call. Returns the bridge's content verbatim."""
        try:
            return model_bridge.generate(
                self.bridge,
                purpose="diagnose",
                system=_DIAGNOSIS_SYSTEM_PROMPT,
                user=_diagnosis_user_text(request),
            )
        except (BridgeError, BridgeUnavailable) as exc:
            raise _bridge_failure(exc) from exc


# --------------------------------------------------------------------------------------
# Planner adapter
# --------------------------------------------------------------------------------------


@dataclass
class LlmPlanner:
    """A :class:`~actionmesh.core.planner.Planner` backed by a model, with a fallback.

    The fallback is not decoration. When the model cannot be reached, or answers with
    nothing this deployment registers, the deterministic planner still answers — and
    the returned plan's notes say which one did. A user is never told a model planned
    something it did not.
    """

    provider: LlmProvider
    fallback: Planner
    known_action: Callable[[str], bool]
    definition_for: Callable[[str], ActionDefinition] | None = None

    def plan(self, intent: str) -> Plan:
        local = self.fallback.plan(intent)
        if local.actions and not local.notes and all(
            action.type in {MAC_APP_ACTION, MAC_APP_STATUS} for action in local.actions
        ):
            return local
        try:
            asyncio.get_running_loop()
        except RuntimeError:
            pass
        else:
            # Called on the server's event loop. A blocking HTTPS round trip here would
            # stall every other request in the process, so the honest answer is the
            # fallback plus a note, not a silent stall.
            return self._fallback(
                intent, "the model call must run off the event loop; this request was "
                "planned deterministically"
            )
        try:
            raw = self.provider.propose(intent)
        except LlmError as exc:
            return self._fallback(
                intent, f"the model did not answer this request ({exc})"
            )
        try:
            proposal = validate_proposal(raw, self.known_action)
        except LlmError as exc:
            return self._fallback(intent, f"the model's answer was discarded ({exc})")
        if not proposal.actions:
            detail = "; ".join(proposal.notes) or "it proposed no action this build registers"
            # The proposal's own notes are carried as *separate* notes rather than
            # folded into the parenthetical. Downstream code recognises a dropped
            # capability by the note's opening words, and squashing them into one
            # sentence would turn "you asked for X, which is not offered here" into
            # "I did not understand you" — a different problem, and the wrong one.
            return self._fallback(
                intent,
                f"the model proposed nothing usable ({detail})",
                proposal.notes,
            )
        if self.definition_for is not None:
            # A parameter check rejects one *action*, not the whole proposal. Dropping
            # the plan because one entry was malformed threw away valid neighbouring
            # actions the model got right, and `validate_proposal` already drops bad
            # entries individually -- so this loop follows the same rule. What is kept
            # is still re-checked by the registry at authorization, so an action that
            # reaches the executor has passed this same schema check there.
            kept: list[tuple[str, dict[str, Any]]] = []
            rejected: list[str] = []
            for action_type, parameters in proposal.actions:
                try:
                    check_params(self.definition_for(action_type), parameters)
                except ValidationError:
                    rejected.append(action_type)
                    continue
                kept.append((action_type, parameters))
            if not kept:
                return self._fallback(
                    intent, "the model supplied invalid action parameters"
                )
            if rejected:
                proposal = LlmProposal(
                    actions=tuple(kept),
                    notes=(
                        *proposal.notes,
                        "dropped an action whose parameters were invalid: "
                        + ", ".join(rejected),
                    ),
                )
        return Plan(
            intent=intent,
            actions=tuple(
                ProposedAction(type=action_type, parameters=dict(parameters))
                for action_type, parameters in proposal.actions
            ),
            notes=(
                f"planned by {getattr(self.provider, 'name', 'the model')}",
                *proposal.notes,
            ),
        )

    async def plan_async(self, intent: str) -> Plan:
        """Off-loop entry for an ``async`` route. Never blocks the server."""
        return await asyncio.to_thread(self.plan, intent)

    def _fallback(self, intent: str, reason: str, extra: tuple[str, ...] = ()) -> Plan:
        base = self.fallback.plan(intent)
        return Plan(
            intent=base.intent,
            actions=base.actions,
            notes=(reason, "the deterministic planner answered instead", *extra, *base.notes),
        )


# --------------------------------------------------------------------------------------
# Construction
# --------------------------------------------------------------------------------------


def build_provider(
    config: LlmConfig,
    *,
    environ: Mapping[str, str] | None = None,
    catalog: Callable[[], Sequence[Sequence[Any]]] | None = None,
    bridge: BridgeConfig | None = None,
    switch: Any = None,
) -> tuple[LlmProvider | None, str]:
    """Resolve the configured provider, or explain why nothing was resolved.

    The second element is always user-visible text. It is empty only when no provider
    was requested; it names what is configured and why it cannot be used otherwise.

    ``bridge`` is the C41 desktop socket (:class:`~actionmesh.voiceos.model_bridge.
    BridgeConfig`). It only matters for ``provider == "desktop"``; passing it when
    another provider is configured is harmless and ignored, so a caller can construct
    it once at startup without branching.

    ``switch`` is the :class:`~actionmesh.voiceos.trust_switch.TrustSwitch`. When it is
    supplied, the adapter is wrapped so **every** call is routed before transmission:
    a provider this process dials directly passes its own endpoint, and the desktop
    bridge passes a resolver that asks the shell where the request would go *now*. The
    gate lives here rather than in each adapter so a provider added later cannot skip
    it by forgetting to ask.
    """
    if not config.requested:
        return None, ""
    provider = config.provider.strip().lower()
    if provider not in AVAILABLE_PROVIDERS:
        unwired = UnwiredProvider(name=config.provider, model=config.model)
        return None, unwired.reason
    if provider == "desktop":
        # The bridge is the credential's stand-in: no socket/token pair means there is
        # nothing to ask, and the reason has to name both variables so an operator can
        # fix it without reading this file.
        if bridge is None or not bridge.configured:
            return None, (
                "provider 'desktop' is configured but no model bridge is available "
                f"(set {ENV_BRIDGE_SOCKET} and {ENV_BRIDGE_TOKEN} in this process's "
                "environment; the desktop app supplies both at launch), so the "
                "deterministic planner answered this request instead"
            )
        desktop = DesktopProvider(
            name="desktop",
            bridge=bridge,
            model=config.model or DEFAULT_MODEL,
            catalog=catalog or (lambda: ()),
        )
        return (
            routed_provider(
                desktop, switch, provenance=bridge_provenance(bridge)
            ),
            "",
        )
    if provider == "anthropic":
        key = api_key_from_env(environ)
        if not key:
            return None, (
                "provider 'anthropic' is configured but no credential is present "
                f"(set {ENV_API_KEY}, or the conventional {ENV_API_KEY_FALLBACK}), so the "
                "deterministic planner answered this request instead"
            )
        return (
            routed_provider(
                AnthropicProvider(
                    name="anthropic",
                    model=config.model or DEFAULT_MODEL,
                    api_key=key,
                    timeout_s=config.timeout_s,
                    max_tokens=config.max_tokens,
                    catalog=catalog or (lambda: ()),
                ),
                switch,
                endpoint=ANTHROPIC_ENDPOINT,
            ),
            "",
        )
    if provider == "openai_compatible":
        # The operator's opt-in is the base URL. Unset means the transport is not
        # allowed to dial anything, and the reason says exactly which variable to set
        # — the same honest "no destination" the Anthropic path reports without a key.
        base_url = openai_compatible_base_url(environ)
        if not base_url:
            return None, (
                "provider 'openai_compatible' is configured but no endpoint is "
                f"approved (set {ENV_OPENAI_COMPATIBLE_BASE_URL} to the base URL of the "
                "server to dial, e.g. http://127.0.0.1:1234/v1 for a local runtime), so "
                "the deterministic planner answered this request instead"
            )
        # Validate up front so a malformed or non-local-url option is a stated reason at
        # construction, not an error on the first request.
        try:
            openai_compatible_endpoint(base_url)
        except LlmError as exc:
            return None, (
                f"provider 'openai_compatible' is configured but its endpoint is "
                f"refused ({exc}), so the deterministic planner answered this request "
                "instead"
            )
        return (
            routed_provider(
                OpenAICompatibleProvider(
                    name="openai_compatible",
                    model=config.model or DEFAULT_MODEL,
                    base_url=base_url,
                    api_key=openai_compatible_key_from_env(environ),
                    timeout_s=config.timeout_s,
                    max_tokens=config.max_tokens,
                    catalog=catalog or (lambda: ()),
                ),
                switch,
                # The TrustSwitch classifies by endpoint: a loopback URL is a local
                # runtime (confidential content may stay), a remote https URL is not.
                endpoint=base_url,
            ),
            "",
        )
    # Unreachable while AVAILABLE_PROVIDERS and this branch agree; a mismatch means a
    # provider was added to the set without an adapter, which must fail loudly.
    raise LlmError(f"provider {config.provider!r} is listed but not implemented")


def build_planner(
    provider: LlmProvider | None,
    fallback: Planner,
    known_action: Callable[[str], bool],
    *,
    definition_for: Callable[[str], ActionDefinition] | None = None,
) -> Planner:
    """Wrap a live provider in a planner, or hand back the deterministic one."""
    if provider is None:
        return fallback
    return LlmPlanner(provider, fallback, known_action, definition_for)


def build_analyst(
    config: LlmConfig,
    *,
    environ: Mapping[str, str] | None = None,
    bridge: BridgeConfig | None = None,
    switch: Any = None,
) -> tuple[AnalysisProvider | None, str]:
    """Resolve the provider for the explicit analysis step, or explain why not.

    Kept separate from :func:`build_provider` because the two answer different
    questions. Planning asks "what could carry out this request?" and needs the action
    catalogue. Diagnosis asks "what does this excerpt show?" and needs nothing but the
    excerpt — so the analyst is built even in a deployment that has stopped planning
    with a model, and its absence never changes what a plan is allowed to be.

    The second element is user-visible text, empty when a provider was resolved.
    """
    if not config.requested:
        return None, "no model provider is configured for analysis"
    provider = config.provider.strip().lower()
    if provider not in AVAILABLE_PROVIDERS:
        return None, (
            f"provider {config.provider!r} is configured, but this build has no approved "
            "outbound transport for it, so nothing was sent"
        )
    if provider == "desktop":
        if bridge is None or not bridge.configured:
            return None, (
                "provider 'desktop' is configured but no model bridge is available "
                f"(set {ENV_BRIDGE_SOCKET} and {ENV_BRIDGE_TOKEN} in this process's "
                "environment; the desktop app supplies both at launch), so the excerpt "
                "was not sent anywhere"
            )
        analyst: AnalysisProvider = DesktopAnalyst(
            name="desktop",
            bridge=bridge,
            model=config.model or DEFAULT_MODEL,
        )
        if switch is not None:
            analyst = RoutedAnalyst(
                analyst, switch, provenance=bridge_provenance(bridge)
            )
        return analyst, ""
    if provider == "openai_compatible":
        base_url = openai_compatible_base_url(environ)
        if not base_url:
            return None, (
                "provider 'openai_compatible' is configured but no endpoint is approved "
                f"(set {ENV_OPENAI_COMPATIBLE_BASE_URL}), so the excerpt was not sent "
                "anywhere"
            )
        try:
            openai_compatible_endpoint(base_url)
        except LlmError as exc:
            return None, (
                f"provider 'openai_compatible' is configured but its endpoint is refused "
                f"({exc}), so the excerpt was not sent anywhere"
            )
        analyst = OpenAICompatibleAnalyst(
            name="openai_compatible",
            model=config.model or DEFAULT_MODEL,
            base_url=base_url,
            api_key=openai_compatible_key_from_env(environ),
            timeout_s=max(config.timeout_s, 20.0),
            max_tokens=max(config.max_tokens, 1024),
        )
        if switch is not None:
            analyst = RoutedAnalyst(analyst, switch, endpoint=base_url)
        return analyst, ""
    key = api_key_from_env(environ)
    if not key:
        return None, (
            f"provider {config.provider!r} is configured but no credential is present "
            f"(set {ENV_API_KEY}, or the conventional {ENV_API_KEY_FALLBACK}), so the "
            "excerpt was not sent anywhere"
        )
    analyst = AnthropicAnalyst(
        name="anthropic",
        model=config.model or DEFAULT_MODEL,
        api_key=key,
        timeout_s=max(config.timeout_s, 20.0),
        max_tokens=max(config.max_tokens, 1024),
    )
    if switch is not None:
        analyst = RoutedAnalyst(analyst, switch, endpoint=ANTHROPIC_ENDPOINT)
    return analyst, ""


def build_catalogue(
    actions: Sequence[Any],
) -> Callable[[], Sequence[tuple[str, str, tuple[str, ...]]]]:
    """A catalogue callable over registered action definitions, computed once.

    Each row is ``(name, short description, required parameter names)``. The required
    *names* travel so a model can address the right key — a create needs a ``path``, not
    a ``name`` — while the parameter *values*, types and examples deliberately do not:
    a model told an example value is invited to copy it where the request supplied none.
    A planner that had no key names could only guess, and a guess is refused by
    ``check_params``, which turns every parameterised request into a silent fallback.
    """

    def describe() -> Sequence[tuple[str, str, tuple[str, ...]]]:
        rows: list[tuple[str, str, tuple[str, ...]]] = []
        for action in actions:
            name = str(getattr(action, "name", "") or "").strip()
            if not name:
                continue
            description = " ".join(str(getattr(action, "description", "") or "").split())
            schema = getattr(action, "input_schema", None) or {}
            required = schema.get("required", []) if isinstance(schema, dict) else []
            keys = tuple(str(k) for k in required if isinstance(k, str) and k)
            rows.append((name, description[:160], keys))
        return rows

    return describe


__all__ = [
    "ANTHROPIC_ENDPOINT",
    "ANTHROPIC_VERSION",
    "AVAILABLE_PROVIDERS",
    "CHAT_COMPLETIONS_PATH",
    "DEFAULT_MODEL",
    "DIAGNOSE_TOOL_NAME",
    "ENV_API_KEY",
    "ENV_API_KEY_FALLBACK",
    "ENV_BRIDGE_SOCKET",
    "ENV_BRIDGE_TOKEN",
    "ENV_MAX_TOKENS",
    "ENV_MODEL",
    "ENV_OPENAI_COMPATIBLE_API_KEY",
    "ENV_OPENAI_COMPATIBLE_BASE_URL",
    "ENV_PROVIDER",
    "ENV_TIMEOUT_S",
    "AnalysisProvider",
    "AnalysisRequest",
    "AnthropicAnalyst",
    "AnthropicProvider",
    "BridgeConfig",
    "BridgeError",
    "BridgeUnavailable",
    "DesktopAnalyst",
    "DesktopProvider",
    "LlmConfig",
    "LlmError",
    "LlmPlanner",
    "LlmProposal",
    "LlmProvider",
    "OpenAICompatibleAnalyst",
    "OpenAICompatibleProvider",
    "Poster",
    "RoutedAnalyst",
    "RoutedProvider",
    "UnwiredProvider",
    "api_key_from_env",
    "bridge_config_from_env",
    "bridge_provenance",
    "build_analyst",
    "build_catalogue",
    "build_planner",
    "build_provider",
    "llm_config_from_env",
    "openai_compatible_base_url",
    "openai_compatible_endpoint",
    "openai_compatible_key_from_env",
    "routed_provider",
    "validate_proposal",
]