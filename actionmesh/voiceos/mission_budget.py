"""MissionBudget — one spend ceiling for everything a mission causes.

A mission is one request the user made and everything done on its behalf. Once it can
spawn helpers (AgentArena), the interesting failure is not a badly-behaved helper: it
is an aggregate that nobody owns. Three agents each staying "under budget" can spend
three times what the user allowed, and a fresh agent created halfway through starts
with a full allowance unless the ceiling is the *mission's* and every participant
holds the same object.

So this module has one rule: **a child shares the parent's ledger by reference, never
by copy.** :meth:`MissionBudget.child` returns a view that spends from the same
counters; it can only be *narrower* (a per-child slice), never wider, and creating one
does not reset anything.

What is counted, and what is not
--------------------------------
Counted: model calls, total tokens when the transport reports them, failures, and
wall-clock duration. Not counted: money. No provider in this build returns a price,
and a cost figure computed from a hard-coded rate table would be a guess dressed as a
measurement — the platform's rule is that unknown is reported as unknown. ``cost`` is
therefore a field a caller may set from a real bill, and it stays ``None`` otherwise.

The same rule governs tokens: a provider that reports usage gives a real number, one
that does not gives ``None``, and a meeting of the two reports ``None`` rather than a
partial sum that looks precise.
"""

from __future__ import annotations

import threading
import time
from dataclasses import dataclass, field
from enum import StrEnum
from typing import Any


class SpendKind(StrEnum):
    """Why a mission stopped, when it did."""

    CALLS = "calls"
    TOKENS = "tokens"
    SECONDS = "seconds"
    FAILURES = "failures"


@dataclass
class MissionCounters:
    """The mutable ledger every view of one mission spends from.

    Kept as its own object so a child budget can hold it *and* its own slice limits
    without either being a second ledger. Nothing here validates; the views do.
    """

    calls: int = 0
    tokens: int | None = 0
    failures: int = 0
    #: Calls claimed and not yet settled. Counted against the ceiling so a slot is
    #: not handed to two agents while the first is still thinking.
    reserved: int = 0
    #: Measured cost, when a caller has a real figure. ``None`` means "not billed or
    #: not observable", which is not the same as zero.
    cost: float | None = None
    started_at: float = field(default_factory=time.monotonic)
    ended_at: float | None = None

    @property
    def elapsed_s(self) -> float:
        end = self.ended_at if self.ended_at is not None else time.monotonic()
        return max(0.0, end - self.started_at)


@dataclass(frozen=True)
class MissionLimits:
    """What one view of a mission may spend. Zero means unlimited, as elsewhere."""

    max_calls: int = 0
    max_tokens: int = 0
    max_seconds: float = 0.0
    max_failures: int = 0

    def as_dict(self) -> dict[str, Any]:
        return {
            "max_calls": self.max_calls or None,
            "max_tokens": self.max_tokens or None,
            "max_seconds": self.max_seconds or None,
            "max_failures": self.max_failures or None,
        }


class MissionBudget:
    """One mission's spend, and a ceiling that every participant shares.

    A root budget owns counters and root limits. :meth:`child` returns another view
    onto the *same* counters with limits no looser than the root's — the intersection
    of the root's remaining allowance and the child's asked-for slice. Spending
    through any view moves the shared number, so ``root.calls`` after two children
    have each made one call reads 2.
    """

    def __init__(
        self,
        limits: MissionLimits | None = None,
        *,
        counters: MissionCounters | None = None,
        label: str = "mission",
        shared_lock: threading.Lock | None = None,
    ) -> None:
        self._counters = counters if counters is not None else MissionCounters()
        self._lock = shared_lock if shared_lock is not None else threading.Lock()
        self._limits = limits or MissionLimits()
        self._label = label
        #: The views created from this one, so a parent can report who spent what.
        self._children: list[MissionBudget] = []

    # -- identity ----------------------------------------------------------
    @property
    def label(self) -> str:
        return self._label

    @property
    def counters(self) -> MissionCounters:
        """The shared ledger. Exposed for reporting; mutate through the methods."""
        return self._counters

    @property
    def limits(self) -> MissionLimits:
        return self._limits

    @property
    def children(self) -> tuple[MissionBudget, ...]:
        return tuple(self._children)

    # -- spending ----------------------------------------------------------
    def child(self, label: str, limits: MissionLimits | None = None) -> MissionBudget:
        """A view for a helper: same ledger, its own (narrower) slice.

        The slice is intersected with the root's limits, so asking for a wider
        allowance than the mission has cannot widen it. Creating a child never adds
        to the counters — a mission that spawns ten agents it does not use spends
        nothing on them.
        """
        asked = limits or MissionLimits()
        view = MissionBudget(
            _narrow(self._limits, asked),
            counters=self._counters,
            label=label,
            shared_lock=self._lock,
        )
        self._children.append(view)
        return view

    def record(
        self,
        *,
        tokens: int | None = None,
        failed: bool = False,
        cost: float | None = None,
    ) -> None:
        """Record one completed provider call.

        ``tokens=None`` means the provider did not report usage. It poisons the
        total to ``None`` rather than silently under-counting: a budget that reports
        "3 of 10 tokens used" after an unreported call is worse than one that admits
        it does not know, because the first invites a decision the second prevents.
        """
        shared = self._counters
        shared.calls += 1
        if shared.reserved > 0:
            # A settled call consumes its claim. A caller that reports without one
            # must not inflate the reserved count for calls that never claimed.
            shared.reserved -= 1
        if failed:
            shared.failures += 1
        if tokens is None:
            shared.tokens = None
        elif shared.tokens is not None:
            shared.tokens += max(0, int(tokens))
        if cost is not None:
            shared.cost = (shared.cost or 0.0) + cost

    def finish(self) -> None:
        """Mark the mission ended, freezing the elapsed figure."""
        if self._counters.ended_at is None:
            self._counters.ended_at = time.monotonic()

    # -- decisions ---------------------------------------------------------
    def exhausted(self) -> str:
        """The reason this view refuses more work, or ``""``.

        Checked *before* a call, so a mission that runs out declines to start the
        next one rather than truncating one already under way.

        This is the *predicate*; a caller that needs to act on it atomically uses
        :meth:`reserve`, because between this returning ``""`` and the call starting a
        sibling agent could have taken the last slot.
        """
        shared = self._counters
        limits = self._limits
        if limits.max_calls and shared.calls + shared.reserved >= limits.max_calls:
            return f"call budget exhausted ({limits.max_calls})"
        if limits.max_failures and shared.failures >= limits.max_failures:
            return f"failure budget exhausted ({limits.max_failures})"
        if limits.max_tokens and shared.tokens is not None and shared.tokens >= limits.max_tokens:
            return f"token budget exhausted ({limits.max_tokens})"
        # A token ceiling with an unknown count cannot be proven unspent, so a
        # mission that has lost track of its usage stops rather than runs blind.
        if limits.max_tokens and shared.tokens is None:
            return "token usage is unknown, so the token budget cannot be honoured"
        if limits.max_seconds and shared.elapsed_s >= limits.max_seconds:
            return f"time budget exhausted ({limits.max_seconds:g}s)"
        return ""

    def reserve(self) -> Reservation | None:
        """Claim one call's worth of allowance *atomically*, or ``None`` if spent.

        The check and the claim happen under the shared ledger's lock, so two agents
        racing for the last slot cannot both win. A caller that gets a reservation
        must settle it with :meth:`Reservation.commit` (after the call) or
        :meth:`Reservation.release` (if the call never happened) — a reservation that
        is simply dropped would leak allowance and eventually wedge the mission at
        "budget exhausted" with nothing spent.

        The reservation counts against the *call* ceiling immediately, and the token
        ceiling only once real usage is known: reserving tokens before a call would
        need an estimate, and an estimate is the thing this module refuses to invent.
        """
        with self._lock:
            spent = self.exhausted()
            if spent:
                return None
            self._counters.reserved += 1
            return Reservation(self)

    def allows(self) -> bool:
        return not self.exhausted()

    # -- reporting ---------------------------------------------------------
    def snapshot(self) -> dict[str, Any]:
        """What was measured, with every unknown stated as unknown.

        ``cost`` and ``tokens`` are ``None`` when unmeasured — never zero, and never
        a figure derived from a rate table this build does not have. ``spent_by``
        lists children so a reader can see the aggregate is the sum of real calls.
        """
        shared = self._counters
        return {
            "label": self._label,
            "limits": self._limits.as_dict(),
            "calls": shared.calls,
            "tokens": shared.tokens,
            "failures": shared.failures,
            "cost": shared.cost,
            "elapsed_s": round(shared.elapsed_s, 3),
            "exhausted": self.exhausted(),
            "spent_by": [child.snapshot() for child in self._children],
        }


def _narrow(root: MissionLimits, asked: MissionLimits) -> MissionLimits:
    """The tighter of two limits, field by field; zero (unlimited) loses to a number."""
    def pick(a: int | float, b: int | float) -> int | float:
        if not a:
            return b
        if not b:
            return a
        return min(a, b)

    return MissionLimits(
        max_calls=int(pick(root.max_calls, asked.max_calls)),
        max_tokens=int(pick(root.max_tokens, asked.max_tokens)),
        max_seconds=float(pick(root.max_seconds, asked.max_seconds)),
        max_failures=int(pick(root.max_failures, asked.max_failures)),
    )


__all__ = [
    "MissionBudget",
    "MissionCounters",
    "MissionLimits",
    "Reservation",
    "SpendKind",
]


class Reservation:
    """One claimed call slot. Must be committed or released.

    A reservation exists so the check and the claim are one operation: without it two
    agents can both read "one slot left" and both take it. It is deliberately not a
    context manager — a `with` block would release on the way out even after a
    *successful* call, which is exactly when the slot must stay spent — so the caller
    states which happened.
    """

    def __init__(self, budget: MissionBudget) -> None:
        self._budget = budget
        self._settled = False

    def commit(self, *, tokens: int | None = None, failed: bool = False) -> None:
        """Record the call this reserved: the slot is spent and usage is charged."""
        if self._settled:
            return
        self._settled = True
        self._budget.record(tokens=tokens, failed=failed)

    def release(self) -> None:
        """Return the slot because the call never happened."""
        if self._settled:
            return
        self._settled = True
        with self._budget._lock:
            if self._budget._counters.reserved > 0:
                self._budget._counters.reserved -= 1

    def __enter__(self) -> Reservation:
        return self

    def __exit__(self, exc_type: object, exc: object, tb: object) -> None:
        # An exception on the way out means no answer was produced, so the slot goes
        # back unless the caller already settled it.
        if exc_type is not None:
            self.release()
