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

import re
import time
from dataclasses import dataclass, field
from enum import StrEnum
from typing import Any

from actionmesh.voiceos.llm import AVAILABLE_PROVIDERS, LlmError


class ProviderKind(StrEnum):
    """Whether a provider's endpoint is on this machine or somewhere else."""

    LOCAL = "local"
    CLOUD = "cloud"

class ExecutionClass(StrEnum):
    """What a provider *actually does* with a request.

    A loopback URL is not proof of local inference: a proxy can listen on
    ``localhost`` and forward every request to a cloud API. Treating "the endpoint is
    local" as "the content stayed here" is the mistake this enum exists to prevent,
    so the cases are kept apart rather than collapsed into a boolean.

    ``VERIFIED_LOCAL_RUNTIME`` and ``DECLARED_LOCAL_RUNTIME`` both permit confidential
    content, but they are not the same claim and are reported apart. The first is
    established by configuration itself — a runtime whose whole purpose is local
    inference, at a loopback address, which is two independent facts. The second
    rests on the operator's own word about a generic endpoint, which is worth acting
    on but is not evidence this code produced, and a UI that showed them identically
    would be overstating what is known.

    ``UNKNOWN_UPSTREAM`` is the fail-closed default. A provider whose configuration
    does not establish where requests go is not treated as local, because the cost of
    being wrong is content leaving the machine.
    """

    VERIFIED_LOCAL_RUNTIME = "verified_local_runtime"
    DECLARED_LOCAL_RUNTIME = "declared_local_runtime"
    LOCAL_PROXY_REMOTE_UPSTREAM = "local_proxy_remote_upstream"
    REMOTE_PROVIDER = "remote_provider"
    UNKNOWN_UPSTREAM = "unknown_upstream"

    @property
    def stays_local(self) -> bool:
        """Whether content may be kept here, per what is known about this provider."""
        return self in {
            ExecutionClass.VERIFIED_LOCAL_RUNTIME,
            ExecutionClass.DECLARED_LOCAL_RUNTIME,
        }

    @property
    def verified(self) -> bool:
        """Whether *this code* established locality, rather than taking someone's word."""
        return self is ExecutionClass.VERIFIED_LOCAL_RUNTIME

#: Providers whose endpoint is this machine. A local runtime is the only thing that
#: qualifies; everything else is a network destination by definition.
LOCAL_PROVIDERS: frozenset[str] = frozenset({"lmstudio", "local", "ollama"})

class Privacy(StrEnum):
    """How far a piece of content is allowed to travel.

    Ordered from most to least restrictive. ``CONFIDENTIAL`` content names files or
    data the user has not offered to a third party; ``RESTRICTED`` is the class above
    it for content that may be handled at all only under an explicit policy, and
    ``LOCAL_ONLY`` means the user said it may not leave the machine.
    """

    LOCAL_ONLY = "local_only"
    RESTRICTED = "restricted"
    CONFIDENTIAL = "confidential"
    INTERNAL = "internal"
    PUBLIC = "public"

#: The order used for "at least this private" comparisons.
_PRIVACY_RANK = {
    Privacy.PUBLIC: 0,
    Privacy.INTERNAL: 1,
    Privacy.CONFIDENTIAL: 2,
    Privacy.RESTRICTED: 3,
    Privacy.LOCAL_ONLY: 4,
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

def execution_class(provider: str, endpoint: str = "", *, declared: str = "") -> ExecutionClass:
    """What this provider will do with a request, as far as configuration can say.

    ``declared`` is the provenance the provider record supplies. It is trusted only to
    make the answer *more* restrictive than the endpoint implies: a proxy that states it
    forwards upstream is classified as forwarding even though its listener is loopback,
    because that statement is exactly the fact a URL cannot show.

    A declaration of local inference is honoured but reported as
    ``DECLARED_LOCAL_RUNTIME``, never ``VERIFIED_LOCAL_RUNTIME``: this code did not
    establish it, and a caller that shows the two identically would be presenting an
    operator's belief as a measurement.

    The rules, in order:

    * a first-party vendor API is ``REMOTE_PROVIDER`` whatever the endpoint says --
      pointing it at localhost does not change which company answers;
    * a provider the configuration *declares* to be a proxy to a remote upstream is
      ``LOCAL_PROXY_REMOTE_UPSTREAM``;
    * a **known local runtime** (LM Studio, Ollama, llama.cpp) at a loopback endpoint is
      ``VERIFIED_LOCAL_RUNTIME`` -- two independent facts, both from configuration;
    * a **generic** provider id whose operator *declares* local inference at a loopback
      endpoint is ``DECLARED_LOCAL_RUNTIME`` -- acted on, but labelled as a belief;
    * a **generic** provider id at a loopback endpoint with no declaration is
      ``UNKNOWN_UPSTREAM``. The same listener could be LM Studio or a gateway
      forwarding every request to a cloud API, and a URL cannot tell them apart.
      Treating loopback as proof is how confidential content would leave the machine
      through a proxy that merely happens to be local;
    * any other endpoint is ``REMOTE_PROVIDER``.
    """
    name = str(provider or "").strip().lower()
    declared_class = str(declared or "").strip().lower()
    if name in REMOTE_PROVIDERS:
        return ExecutionClass.REMOTE_PROVIDER
    loopback = bool(endpoint) and _host_of(endpoint) in LOCAL_HOSTS
    # A declaration is honoured only for the classes it can legitimately assert. An
    # operator saying "remote" about a loopback listener makes the answer stricter,
    # which is allowed; an operator saying "verified" about a generic endpoint cannot
    # upgrade the label, because that word is this module's to earn. That upgrade is
    # applied below, after the known-runtime rule has had its turn.
    if declared_class == ExecutionClass.LOCAL_PROXY_REMOTE_UPSTREAM.value:
        return ExecutionClass.LOCAL_PROXY_REMOTE_UPSTREAM
    if name in LOCAL_PROVIDERS:
        if loopback:
            return ExecutionClass.VERIFIED_LOCAL_RUNTIME
        # A runtime id pointed somewhere else is not local: "lmstudio" at a public
        # hostname is a remote destination that happens to be mislabelled.
        return ExecutionClass.REMOTE_PROVIDER if endpoint else ExecutionClass.UNKNOWN_UPSTREAM
    if loopback and declared_class == ExecutionClass.VERIFIED_LOCAL_RUNTIME.value:
        return ExecutionClass.DECLARED_LOCAL_RUNTIME
    if loopback:
        # The case this enum exists for. Not proven local, so not treated as local.
        return ExecutionClass.UNKNOWN_UPSTREAM
    if endpoint:
        return ExecutionClass.REMOTE_PROVIDER
    return ExecutionClass.UNKNOWN_UPSTREAM

def is_local(provider: str, endpoint: str = "", *, declared: str = "") -> bool:
    """True only when the provider positively establishes local inference.

    Delegates to :func:`execution_class`, so a proxy to a remote upstream and an
    unknown upstream both read as *not local* even when their listener is loopback.
    """
    return execution_class(provider, endpoint, declared=declared).stays_local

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

#: Phrases that mean the user is talking about a *place*, not asking a general
#: question. Deliberately narrow: a false positive costs a slower answer from the
#: deterministic planner, a false negative can put a filename on a cloud API.
_PATHLIKE = re.compile(
    r"""(?:~|\$\{?HOME\}?|/Users/|/home/|/Volumes/|/private/|/tmp/)[^\s'"]*""",
    re.VERBOSE,
)

#: Unambiguous requests to keep something on this machine. Matched as whole words so
#: "privately" counts but "private" inside a product name does not become a policy.
_LOCAL_ONLY = re.compile(
    r"\b(?:local[\s-]?only|keep this (?:on my machine|local|private)|"
    r"don'?t (?:send|share|upload) (?:this|it)|do not (?:send|share|upload) (?:this|it)|"
    r"offline only|never leaves? (?:my|this) (?:machine|computer|device))\b",
    re.IGNORECASE,
)

def classify_request_text(text: str) -> Privacy:
    """The classification of a request *from its own words*.

    This is how the ladder gets a non-default input on the planning path. The payload
    of a planning call is the user's sentence plus action names, so the sentence is
    the only thing that can raise the class — and it should, because a request that
    names a path is asking about a file the user has not offered to anyone.

    It is intentionally conservative in one direction only: it can raise the class,
    never lower one. The cost of over-classifying is that a request that could have
    been planned by a cloud model falls back to the deterministic planner with a
    stated reason; the cost of under-classifying is a path or a private instruction
    leaving the machine. The first is an inconvenience, the second is a leak.

    The patterns are narrow on purpose. "What is on my calendar" must not classify as
    confidential just because it is personal-sounding, or every ordinary request would
    stop reaching a model and the gate would be turned off by whoever found it
    annoying.
    """
    if not text:
        return Privacy.PUBLIC
    if _LOCAL_ONLY.search(text):
        return Privacy.LOCAL_ONLY
    if _PATHLIKE.search(text):
        return Privacy.CONFIDENTIAL
    return Privacy.PUBLIC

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

    def snapshot(self) -> dict[str, object]:
        """What was measured, with unknown values stated as unknown.

        ``max_tokens``/``max_requests`` of zero mean unlimited, and are reported as
        ``None`` rather than ``0`` so a client cannot render them as "no budget left".
        Cost is deliberately absent: this layer counts tokens and requests, which
        providers report; it does not invent a price for a model it did not bill.
        """
        return {
            "max_tokens": self.max_tokens or None,
            "used_tokens": self.used_tokens,
            "max_requests": self.max_requests or None,
            "requests": self.requests,
            "exhausted": self.exhausted(),
        }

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
    #: What the accepted provider will do with the request. Carried on the decision so
    #: a caller can show the user *why* it was allowed, rather than only that it was.
    execution: ExecutionClass = ExecutionClass.UNKNOWN_UPSTREAM

    def as_dict(self) -> dict[str, object]:
        return {
            "allowed": self.allowed,
            "provider": self.provider,
            "privacy": self.privacy.value,
            "reason": self.reason,
            "fallback_used": self.fallback_used,
            "execution": self.execution.value,
        }

class TrustSwitch:
    """Chooses a provider for a request, subject to privacy and health rules.

    The candidate order is: the configured provider first, then any fallback the
    caller allows. A candidate is skipped — not chosen — when it is unhealthy, when
    its endpoint is remote and the content may not leave the machine, or when the
    budget is spent. When nothing survives, the decision says so.
    """

    def __init__(self, mission: Any = None) -> None:
        self._health: dict[str, ProviderHealth] = {}
        self.budget = TokenBudget()
        #: The mission whose ledger every call is charged to, when one is attached.
        #: ``None`` keeps the switch usable standalone (tests, an embedding), and the
        #: absence is visible rather than silently defaulting to an unlimited mission.
        self.mission = mission

    # -- observation -------------------------------------------------------
    def health(self, provider: str) -> ProviderHealth:
        record = self._health.get(provider)
        if record is None:
            record = ProviderHealth(provider=provider)
            self._health[provider] = record
        return record

    def report(
        self, provider: str, *, ok: bool, latency_s: float | None = None,
        detail: str = "", tokens: int | None = None,
    ) -> None:
        """Record what actually happened when a provider was called.

        This is the only writer of health, and it exists so circuit breaking and
        latency reporting are based on real calls rather than assumptions.

        ``tokens`` is ``None`` by default: a provider that does not report usage is
        the common case, and recording that as 0 would make a token budget look
        unspent. The mission budget, when one is attached, treats ``None`` the same
        way — as unknown rather than free.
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
        self.budget.record(tokens or 0)
        # The mission ledger is separate from the token counter above on purpose: the
        # TokenBudget is a per-process token/request ceiling that predates missions,
        # and the mission budget is the thing helpers share. Both are told about every
        # call so neither can be bypassed by a caller that reports to only one.
        if self.mission is not None:
            self.mission.record(tokens=tokens, failed=not ok)

    def snapshot(self) -> list[dict[str, object]]:
        return [record.as_dict() for record in self._health.values()]

    # -- routing -----------------------------------------------------------
    def route(
        self,
        *,
        configured: str,
        privacy: Privacy,
        endpoint: str = "",
        declared: str = "",
        fallbacks: tuple[str, ...] = (),
        now: float | None = None,
    ) -> RoutingDecision:
        """Choose where this request may go.

        ``configured`` is what the user asked for. It is honoured whenever policy
        permits, because a routing layer that quietly overrode the user's choice
        would be indistinguishable from a broken setting.

        ``declared`` is the provider's own provenance. A proxy that states it forwards
        upstream is refused confidential content even though its listener is loopback.
        """
        spent = self.budget.exhausted()
        if spent:
            return RoutingDecision(
                allowed=False, privacy=privacy, reason=f"refusing to start work: {spent}"
            )
        if self.mission is not None:
            # The mission ceiling is checked here, before a candidate is chosen, so a
            # spent mission declines the call rather than routing it and discovering
            # the refusal afterwards. This is the only place a mission can refuse a
            # request, and every model path goes through route().
            mission_spent = self.mission.exhausted()
            if mission_spent:
                return RoutingDecision(
                    allowed=False,
                    privacy=privacy,
                    reason=f"refusing to start work: {mission_spent}",
                )
        candidates = [configured, *fallbacks]
        refused: list[str] = []
        # The class of the candidate that got furthest. A refusal that names why --
        # "content is confidential and this provider is remote_provider" -- is what a
        # user reads, so the decision carries it even when nothing was allowed. An
        # unavailable name is not a destination at all, so it leaves this at unknown.
        refused_execution = ExecutionClass.UNKNOWN_UPSTREAM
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
            execution = execution_class(name, endpoint, declared=declared)
            if rank(privacy) >= rank(Privacy.CONFIDENTIAL) and not execution.stays_local:
                refused_execution = execution
                refused.append(
                    f"{name}: content is {privacy.value} and this provider is "
                    f"{execution.value}"
                )
                continue
            return RoutingDecision(
                allowed=True,
                provider=name,
                privacy=privacy,
                reason=(
                    "configured provider" if index == 0 else "fallback provider"
                ) + ("" if execution.stays_local else f" ({execution.value})"),
                fallback_used=index > 0,
                execution=execution,
            )
        return RoutingDecision(
            allowed=False,
            privacy=privacy,
            reason="no provider may serve this request"
            + (f" ({'; '.join(refused)})" if refused else ""),
            execution=refused_execution,
        )

__all__ = [
    "LOCAL_HOSTS",
    "LOCAL_PROVIDERS",
    "REMOTE_PROVIDERS",
    "CircuitBreaker",
    "ExecutionClass",
    "Privacy",
    "ProviderHealth",
    "ProviderKind",
    "RoutingDecision",
    "TokenBudget",
    "TrustSwitch",
    "classify",
    "classify_request_text",
    "execution_class",
    "is_local",
    "rank",
]
