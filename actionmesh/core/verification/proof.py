"""ProofRoute X — evidence that carries where it came from, and whether it still holds.

The verification layer already answers "did this action's effect happen" from weighted
evidence. What it cannot answer is whether two observations are *independent* — and
that is the question every claim of corroboration actually turns on. Two checks that
read the same file are one check with two names; treating them as agreement is how a
single stale cache is reported as two systems confirming each other.

So this module adds the missing dimension to the evidence the engine already collects:

* every :class:`Observation` names its **source** and how it was obtained;
* corroboration is counted over *distinct sources*, never over observation count;
* a source that went stale, or whose identity does not match the subject being
  verified, does not count — an observation of the wrong thing is worse than none;
* when two observations of the same claim disagree, the result is ``CONFLICTING``,
  not a majority vote.

The five outcomes the roadmap requires are all reachable here — ``VERIFIED``,
``VIOLATED``, ``UNKNOWN``, ``CONFLICTING``, ``REQUIRES_USER`` — and the last is used
where an automated answer would be a guess that belongs to a person.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from enum import StrEnum
from typing import Any


class Outcome(StrEnum):
    """What the evidence supports. Ordered from most to least confident.

    ``REQUIRES_USER`` is not an error: it is the honest answer when the only way to
    resolve a contradiction is a judgement the system must not make on its own.
    """

    VERIFIED = "verified"
    VIOLATED = "violated"
    CONFLICTING = "conflicting"
    REQUIRES_USER = "requires_user"
    UNKNOWN = "unknown"


class SourceKind(StrEnum):
    """How an observation was obtained, which decides how much it can corroborate.

    ``INDEPENDENT`` observations may confirm one another. ``DERIVED`` ones are
    computed from another observation and cannot. ``SAME_PROCESS`` ones share a failure
    mode with the thing they observe: a provider reporting on its own work is the
    canonical case, and it is explicitly not independent of it.
    """

    INDEPENDENT = "independent"
    DERIVED = "derived"
    SAME_PROCESS = "same_process"


@dataclass(frozen=True)
class Observation:
    """One reading of the world, with enough provenance to judge it.

    ``source`` is an identifier for *where* the reading came from — a file path, a
    process probe, a socket. Two observations with the same ``source`` are the same
    evidence no matter how many times they are made, which is the property the whole
    module exists to enforce.

    ``observed_at`` and ``freshness_s`` are used together: an observation older than
    its freshness window is stale and does not count towards a verdict. Both are
    optional so a caller that has no clock reading can still record what it saw — the
    verdict will then simply report the evidence as of unknown age rather than pretend
    it is current.

    ``subject`` binds the reading to what it is a reading *of*. An observation of the
    wrong subject must not be counted towards a claim about a different one.
    """

    source: str
    kind: SourceKind = SourceKind.INDEPENDENT
    #: The value this observation found. Interpretation is the caller's job; this
    #: module only compares observations and counts independent corroboration.
    value: str = ""
    subject: str = ""
    observed_at: float | None = None
    freshness_s: float | None = None
    detail: str = ""

    def __post_init__(self) -> None:
        # Accept the string spelling too: a caller reconstructing an observation from
        # JSON gets "independent", not the enum, and crashing on that would make the
        # type usable only from Python. An unknown value is refused rather than
        # silently treated as independent, because that is the permissive default.
        if not isinstance(self.kind, SourceKind):
            try:
                object.__setattr__(self, "kind", SourceKind(str(self.kind)))
            except ValueError as exc:
                raise ValueError(f"unknown observation kind {self.kind!r}") from exc

    @property
    def corroborating(self) -> bool:
        """Whether this observation can count towards a verdict at all.

        A derived or same-process observation can support its own conclusion but is
        not corroboration: it cannot confirm something, because it shares a failure
        mode with the thing it describes.
        """
        return self.kind is SourceKind.INDEPENDENT

    def fresh(self, *, now: float | None = None) -> bool:
        if self.freshness_s is None or self.observed_at is None:
            return True  # no stated window: cannot say it is stale
        moment = now if now is not None else _now()
        return (moment - self.observed_at) <= self.freshness_s

    def as_dict(self) -> dict[str, Any]:
        return {
            "source": self.source,
            "kind": self.kind.value,
            "value": self.value,
            "subject": self.subject,
            "observed_at": self.observed_at,
            "freshness_s": self.freshness_s,
            "detail": self.detail,
            "corroborating": self.corroborating,
        }


@dataclass(frozen=True)
class ProofResult:
    outcome: Outcome
    #: The distinct sources that contributed, so a reader can see corroboration is
    #: real and not one source restated.
    sources: tuple[str, ...] = ()
    reason: str = ""
    #: Per-observation notes: stale, wrong subject, not corroborating. Kept so a
    #: REJECTED observation is explained rather than silently missing.
    ignored: tuple[str, ...] = field(default_factory=tuple)

    @property
    def verified(self) -> bool:
        return self.outcome is Outcome.VERIFIED

    def as_dict(self) -> dict[str, Any]:
        return {
            "outcome": self.outcome.value,
            "sources": list(self.sources),
            "reason": self.reason,
            "ignored": list(self.ignored),
            "verified": self.verified,
        }


def _now() -> float:
    import time

    return time.monotonic()


def decide(
    observations: tuple[Observation, ...],
    *,
    expected: str,
    subject: str = "",
    now: float | None = None,
    required_sources: int = 1,
) -> ProofResult:
    """Decide whether ``expected`` holds, from observations of ``subject``.

    The decision rules, in order:

    * an observation that is stale, about a different subject, or of a kind that
      cannot corroborate is **kept out** of the count and named in ``ignored`` — the
      reader is told it was seen and why it did not count;
    * if nothing usable remains, the answer is ``UNKNOWN``: absence of evidence is not
      evidence of absence, and this module will not report it as one;
    * if the usable observations disagree about the value, the answer is
      ``CONFLICTING`` — never the majority, because a 2-to-1 split is a dispute, not
      a finding;
    * a single source, however often read, is ``one`` source: reaching
      ``required_sources`` needs that many *distinct* ones, or the answer is
      ``REQUIRES_USER`` when a person's judgement is the only thing that could settle
      it;
    * with enough independent agreement the outcome is ``VERIFIED`` if the agreed
      value matches ``expected``, ``VIOLATED`` if it contradicts it.

    Nothing here runs an action or grants anything. It reads observations and states
    what they support.
    """
    ignored: list[str] = []
    usable: list[Observation] = []
    for obs in observations:
        if subject and obs.subject and obs.subject != subject:
            ignored.append(f"{obs.source}: observes {obs.subject!r}, not {subject!r}")
            continue
        if not obs.fresh(now=now):
            ignored.append(f"{obs.source}: stale")
            continue
        if not obs.corroborating:
            # Still usable for *its own* claim, but it cannot count as corroboration.
            # Recorded as ignored-for-corroboration rather than dropped silently.
            ignored.append(f"{obs.source}: {obs.kind.value}, not independent")
            continue
        usable.append(obs)

    if not usable:
        return ProofResult(
            outcome=Outcome.UNKNOWN,
            reason="no usable observation remained",
            ignored=tuple(ignored),
        )

    # Collapse by source: the same source read twice is one source, and its later
    # reading is not a second confirmation of its earlier one.
    by_source: dict[str, Observation] = {}
    for obs in usable:
        by_source[obs.source] = obs

    values = {obs.value for obs in by_source.values()}
    if len(values) > 1:
        return ProofResult(
            outcome=Outcome.CONFLICTING,
            sources=tuple(sorted(by_source)),
            reason=(
                "independent sources disagree: "
                + ", ".join(f"{name}={by_source[name].value!r}" for name in sorted(by_source))
            ),
            ignored=tuple(ignored),
        )

    value = next(iter(values))
    if len(by_source) < required_sources:
        return ProofResult(
            outcome=Outcome.REQUIRES_USER,
            sources=tuple(sorted(by_source)),
            reason=(
                f"{len(by_source)} independent source(s) is fewer than the "
                f"{required_sources} required; a person must decide"
            ),
            ignored=tuple(ignored),
        )
    outcome = Outcome.VERIFIED if value == expected else Outcome.VIOLATED
    return ProofResult(
        outcome=outcome,
        sources=tuple(sorted(by_source)),
        reason=(
            f"{len(by_source)} independent source(s) agree on {value!r} "
            f"({'matches' if outcome is Outcome.VERIFIED else 'contradicts'} {expected!r})"
        ),
        ignored=tuple(ignored),
    )


__all__ = [
    "Observation",
    "Outcome",
    "ProofResult",
    "SourceKind",
    "decide",
]
