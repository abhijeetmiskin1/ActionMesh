"""TrustSwitch — where a request is allowed to go, decided before it is sent.

The provider adapters themselves already exist (``llm.py``) and the desktop owns
choosing and testing one. What did not exist is the decision layer between them:
which provider a request may use, whether its content may leave this machine, and
what happens when a provider starts failing. That is what lives here.

Three rules shape the whole module:

* **Routing is a policy decision, not a preference.** A local-only request can never
  be satisfied by a cloud provider, whatever the settings say. The caller's intent is
  an input, not an override.
* **Classify conservatively.** Content is assumed to be the most private class
  unless something says otherwise, because the cost of under-classifying is a leak
  and the cost of over-classifying is a slower answer.
* **A failing provider is not retried forever.** A circuit breaker means a dead
  endpoint fails fast and honestly instead of hanging every request behind a timeout.

Nothing here sends anything. It answers "may this go, and where" and returns a
decision a caller can refuse to act on.
"""

from __future__ import annotations

import time
from dataclasses import dataclass, field
from enum import StrEnum

from actionmesh.voiceos.llm import AVAILABLE_PROVIDERS, LlmError


class ProviderKind(StrEnum):
    """Whether a provider's endpoint is on this machine or somewhere else."""

    LOCAL = "local"
    CLOUD = "cloud"

#: Providers whose endpoint is this machine. A local runtime is the only thing that
#: qualifies; everything else is a network destination by definition.
LOCAL_PROVIDERS: frozenset[str] = frozenset({"lmstudio", "local", "ollama"})

class Privacy(StrEnum):
    """How far a piece of content is allowed to travel.

    Ordered from most to least restrictive. ``CONFIDENTIAL`` content names files or
    data the user has not offered to a third party; ``LOCAL_ONLY`` means the user
    said so explicitly.
    """

    LOCAL_ONLY = "local_only"
    CONFIDENTIAL = "confidential"
    INTERNAL = "internal"
    PUBLIC = "public"

#: The order used for "at least this private" comparisons.
_PRIVACY_RANK = {
    Privacy.PUBLIC: 0,
    Privacy.INTERNAL: 1,
    Privacy.CONFIDENTIAL: 2,
    Privacy.LOCAL_ONLY: 3,
}

def rank(privacy: Privacy) -> int:
    return _PRIVACY_RANK[privacy]

#: Provider names whose transport is always remote, whatever endpoint is given. These
#: are the first-party APIs; there is no local form of them.
REMOTE_PROVIDERS: frozenset[str] = frozenset({"anthropic", "openai", "gemini"})

#: Hosts that mean "this machine". ``openai_compatible`` pointed at one of these is a
#: local runtime (LM Studio, Ollama, llama.cpp); pointed anywhere else it is a remote
#: destination, which is why locality is decided by the endpoint rather than the id.
LOCAL_HOSTS: frozenset[str] = frozenset({"localhost", "127.0.0.1", "::1", "0.0.0.0"})

def _host_of(endpoint: str) -> str:
    """The host name in an endpoint URL, or ``""`` when it cannot be read.

    Deliberately tolerant: this runs on configuration the user typed, and a malformed
    URL must classify as *remote* rather than raise in the middle of routing. The
    stdlib parser is used rather than a regex so a URL with userinfo or a port is read
    the way a client would read it.
    """
    from urllib.parse import urlsplit

    try:
        return (urlsplit(endpoint).hostname or "").strip().lower()
    except ValueError:
        return ""

def is_local(provider: str, endpoint: str = "") -> bool:
    """True when a call to this provider would not leave the machine.

    Two ways to qualify: the provider id itself is local-only by construction, or the
    configured endpoint resolves to a loopback host. A first-party API is never local
    even if someone points it at localhost, because its adapter talks to the vendor.
    """
    name = str(provider or "").strip().lower()
    if name in REMOTE_PROVIDERS:
        return False
    if name in LOCAL_PROVIDERS:
        return True
    if not endpoint:
        return False
    return _host_of(endpoint) in LOCAL_HOSTS

def classify(*, project_files: bool = False, explicit: str = "") -> Privacy:
    """The privacy class of a request.

    An explicit statement from the caller wins, but only in the *stricter*
    direction: a caller may say "this is local-only", never "this is public" about
    content that touches project files. Letting a caller downgrade its own
    classification would make the whole ladder decorative.
    """
    stated = Privacy.PUBLIC
    if explicit:
        try:
            stated = Privacy(str(explicit).strip().lower())
        except ValueError as exc:
            raise LlmError(f"unknown privacy class {explicit!r}") from exc
    implied = Privacy.CONFIDENTIAL if project_files else Privacy.PUBLIC
    return stated if rank(stated) > rank(implied) else implied

@dataclass
class CircuitBreaker:
    """Fail fast for a provider that has stopped answering.

    Closed: normal. Open: refusing everything until ``cooldown_s`` has passed. A
    single success closes it again. The point is not to hide errors but to stop a
    dead endpoint from turning every request into a timeout.
    """

    failure_threshold: int = 3
    cooldown_s: float = 30.0
    failures: int = 0
    #: ``None`` means closed. A sentinel number would be indistinguishable from a
    #: genuine opening at that instant, which is exactly the sort of ambiguity a
    #: breaker must not have -- it decides whether traffic is sent at all.
    opened_at: float | None = None

    def allows(self, *, now: float | None = None) -> bool:
        if self.opened_at is None:
            return True
        moment = time.monotonic() if now is None else now
        return moment - self.opened_at >= self.cooldown_s

    def record_success(self) -> None:
        self.failures = 0
        self.opened_at = None

    def record_failure(self, *, now: float | None = None) -> None:
        moment = time.monotonic() if now is None else now
        self.failures += 1
        if self.failures >= self.failure_threshold:
            self.opened_at = moment

@dataclass
class ProviderHealth:
    """Observed behaviour of one provider in this process, not a claim about it.

    ``last_latency_s`` and ``requests`` are measurements. A provider that has never
    been called reports zero requests and no latency, which is different from a
    provider measured at zero milliseconds.
    """

    provider: str
    requests: int = 0
    failures: int = 0
    last_latency_s: float | None = None
    last_failure: str = ""
    breaker: CircuitBreaker = field(default_factory=CircuitBreaker)

    def as_dict(self) -> dict[str, object]:
        return {
            "provider": self.provider,
            "requests": self.requests,
            "failures": self.failures,
            "last_latency_s": self.last_latency_s,
            "last_failure": self.last_failure,
            "available": self.breaker.allows(),
        }

@dataclass
class TokenBudget:
    """A ceiling on how much work one session may spend.

    Counts tokens when the caller reports them and requests always. A budget that is
    exhausted refuses *new* work rather than truncating a request mid-flight: half an
    answer is worse than an honest refusal.
    """

    max_tokens: int = 0
    used_tokens: int = 0
    max_requests: int = 0
    requests: int = 0

    def exhausted(self) -> str:
        """The reason the budget refuses more work, or ``""`` when it allows it."""
        if self.max_requests and self.requests >= self.max_requests:
            return f"request budget exhausted ({self.max_requests})"
        if self.max_tokens and self.used_tokens >= self.max_tokens:
            return f"token budget exhausted ({self.max_tokens})"
        return ""

    def record(self, tokens: int = 0) -> None:
        self.requests += 1
        self.used_tokens += max(0, int(tokens))

@dataclass(frozen=True)
class RoutingDecision:
    """Where a request may go, and why — or why it may not go anywhere.

    ``allowed`` False is a complete answer, not an error to be worked around: it
    names the reason and the caller must surface it rather than silently picking a
    provider the policy refused.
    """

    allowed: bool
    provider: str = ""
    privacy: Privacy = Privacy.PUBLIC
    reason: str = ""
    fallback_used: bool = False

    def as_dict(self) -> dict[str, object]:
        return {
            "allowed": self.allowed,
            "provider": self.provider,
            "privacy": self.privacy.value,
            "reason": self.reason,
            "fallback_used": self.fallback_used,
        }

class TrustSwitch:
    """Chooses a provider for a request, subject to privacy and health rules.

    The candidate order is: the configured provider first, then any fallback the
    caller allows. A candidate is skipped — not chosen — when it is unhealthy, when
    its endpoint is remote and the content may not leave the machine, or when the
    budget is spent. When nothing survives, the decision says so.
    """

    def __init__(self) -> None:
        self._health: dict[str, ProviderHealth] = {}
        self.budget = TokenBudget()

    # -- observation -------------------------------------------------------
    def health(self, provider: str) -> ProviderHealth:
        record = self._health.get(provider)
        if record is None:
            record = ProviderHealth(provider=provider)
            self._health[provider] = record
        return record

    def report(
        self, provider: str, *, ok: bool, latency_s: float | None = None,
        detail: str = "", tokens: int = 0,
    ) -> None:
        """Record what actually happened when a provider was called.

        This is the only writer of health, and it exists so circuit breaking and
        latency reporting are based on real calls rather than assumptions.
        """
        record = self.health(provider)
        record.requests += 1
        if latency_s is not None:
            record.last_latency_s = round(float(latency_s), 3)
        if ok:
            record.breaker.record_success()
        else:
            record.failures += 1
            record.last_failure = detail[:200]
            record.breaker.record_failure()
        self.budget.record(tokens)

    def snapshot(self) -> list[dict[str, object]]:
        return [record.as_dict() for record in self._health.values()]

    # -- routing -----------------------------------------------------------
    def route(
        self,
        *,
        configured: str,
        privacy: Privacy,
        endpoint: str = "",
        fallbacks: tuple[str, ...] = (),
        now: float | None = None,
    ) -> RoutingDecision:
        """Choose where this request may go.

        ``configured`` is what the user asked for. It is honoured whenever policy
        permits, because a routing layer that quietly overrode the user's choice
        would be indistinguishable from a broken setting.
        """
        spent = self.budget.exhausted()
        if spent:
            return RoutingDecision(
                allowed=False, privacy=privacy, reason=f"refusing to start work: {spent}"
            )
        candidates = [configured, *fallbacks]
        refused: list[str] = []
        for index, candidate in enumerate(candidates):
            name = str(candidate or "").strip()
            if not name:
                continue
            if name not in AVAILABLE_PROVIDERS:
                # An unwired provider would answer nothing; choosing it would turn a
                # configuration mistake into a confusing empty result later.
                refused.append(f"{name}: not available in this build")
                continue
            if not self.health(name).breaker.allows(now=now):
                refused.append(f"{name}: circuit open after repeated failures")
                continue
            local = is_local(name, endpoint)
            if rank(privacy) >= rank(Privacy.CONFIDENTIAL) and not local:
                refused.append(
                    f"{name}: content is {privacy.value} and this provider is remote"
                )
                continue
            return RoutingDecision(
                allowed=True,
                provider=name,
                privacy=privacy,
                reason=(
                    "configured provider" if index == 0 else "fallback provider"
                ) + ("" if local else " (remote endpoint)"),
                fallback_used=index > 0,
            )
        return RoutingDecision(
            allowed=False,
            privacy=privacy,
            reason="no provider may serve this request"
            + (f" ({'; '.join(refused)})" if refused else ""),
        )

__all__ = [
    "LOCAL_PROVIDERS",
    "CircuitBreaker",
    "Privacy",
    "ProviderHealth",
    "ProviderKind",
    "RoutingDecision",
    "TokenBudget",
    "TrustSwitch",
    "classify",
    "is_local",
    "rank",
]
