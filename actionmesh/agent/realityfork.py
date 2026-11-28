"""RealityFork X — an approval that binds to exact content, and a reversibility label.

:mod:`actionmesh.agent.parallelworld` already previews a bounded set of file
operations and shows a diff. What it does not do is answer the two questions that
make a preview safe to act on:

* **What exactly was approved?** A preview id is not content. If the operations change
  between review and apply, an approval of the old ones must not carry over.
* **Can this be undone?** Previewing a deletion and approving it without knowing it is
  irreversible is the failure mode this layer exists to prevent.

So this module adds a versioned manifest with a digest over the operations and their
canonical arguments, and a four-way reversibility classification that is *derived from
the operation*, not chosen by whoever asked. Approval binds to the digest: any material
change produces a different digest, and a stored approval for the old one no longer
matches.

The classification is deliberately conservative. A file overwrite is only
"compensatable" when the original bytes were captured; without that it is
"irreversible", because "we could probably restore it" is not a plan. Nothing here
claims guaranteed rollback of an external effect — a deletion cannot be undone by a
local journal no matter how it is recorded.
"""

from __future__ import annotations

import json
from dataclasses import dataclass
from enum import StrEnum
from hashlib import sha256
from typing import Any

#: Bumped when the digest material changes, so a stored manifest from another format
#: can be recognised rather than silently mis-verified.
MANIFEST_VERSION = 1


class Reversibility(StrEnum):
    """How far an operation's effect can be undone, honestly stated.

    ``COMPENSATABLE`` is not ``REVERSIBLE``: the first means a compensating operation
    can be proposed and verified, the second means the effect never happened. Only
    creating a file that still matches what was written is reversible, because removing
    it restores the exact prior state. Everything that loses prior content is at best
    compensatable, and only when that content was captured.
    """

    REVERSIBLE = "reversible"
    COMPENSATABLE = "compensatable"
    PARTIALLY_REVERSIBLE = "partially_reversible"
    IRREVERSIBLE = "irreversible"
    UNKNOWN = "unknown"

    @property
    def may_be_undone(self) -> bool:
        """Whether any automatic undo is sound. ``PARTIALLY`` does not qualify."""
        return self in {Reversibility.REVERSIBLE, Reversibility.COMPENSATABLE}


#: Operation kinds and what undoing one costs, keyed by the names ParallelWorld
#: actually accepts (``_normalise_operations``). Derived from the kind rather than
#: supplied by the caller: whoever asks for a removal has an interest in calling it
#: reversible, so the table is the authority and the request is not.
#:
#: ``edit`` replaces known text inside a file, so it is compensatable when the prior
#: content was captured. ``trash`` moves a file to the platform trash rather than
#: unlinking it, which is why it is *partially* reversible: the bytes survive, but
#: ActionMesh cannot restore them without a supported trash mechanism, and claiming a
#: guaranteed undo would be false.
_KIND_REVERSIBILITY: dict[str, Reversibility] = {
    "create": Reversibility.REVERSIBLE,
    "edit": Reversibility.COMPENSATABLE,
    "copy": Reversibility.REVERSIBLE,
    "rename": Reversibility.COMPENSATABLE,
    "move": Reversibility.COMPENSATABLE,
    "trash": Reversibility.PARTIALLY_REVERSIBLE,
}


def reversibility_of(operation: dict[str, Any], *, original_captured: bool) -> Reversibility:
    """The honest undo cost for one operation.

    A write or move is only compensatable when the original bytes were captured — the
    journal needs something to put back. Without that it is irreversible, and saying
    otherwise would promise an undo that cannot be performed. An unknown operation kind
    is unknown, never assumed reversible.
    """
    kind = str(operation.get("op") or operation.get("kind") or "").strip().lower()
    base = _KIND_REVERSIBILITY.get(kind)
    if base is None:
        return Reversibility.UNKNOWN
    if base in {Reversibility.COMPENSATABLE, Reversibility.PARTIALLY_REVERSIBLE}:
        return base if original_captured else Reversibility.IRREVERSIBLE
    return base


def digest_of(operations: list[dict[str, Any]]) -> str:
    """A digest over the operations, canonicalised.

    Sorted keys and no whitespace, so the same operations always digest the same and a
    reordered argument object is not a different manifest. The order of the operations
    themselves *is* material and is preserved: a move-then-write is not a
    write-then-move.
    """
    material = json.dumps(
        {"version": MANIFEST_VERSION, "operations": operations},
        sort_keys=True,
        separators=(",", ":"),
        ensure_ascii=False,
        default=str,
    )
    return sha256(material.encode("utf-8")).hexdigest()


@dataclass(frozen=True)
class Manifest:
    """A reviewed set of operations, bound to the exact content approved.

    ``digest`` covers the operations; ``approval_digest`` is what an approval records.
    They are the same value, kept as two names so a reader can see that an approval is a
    statement *about a digest* rather than a flag on a preview.
    """

    manifest_id: str
    preview_id: str
    operations: list[dict[str, Any]]
    scope: str = ""
    actor_id: str = ""
    #: Which machine's workspace this was reviewed against. Freshness refuses a
    #: manifest applied to a different device than the one a person looked at.
    device_id: str = ""
    digest: str = ""
    #: The worst reversibility among the operations. A manifest is only as undoable as
    #: its least undoable step, so the summary is the minimum, not the average.
    reversibility: Reversibility = Reversibility.UNKNOWN
    #: Resources whose prior content was captured, which is what makes a write
    #: compensatable at all.
    captured: tuple[str, ...] = ()
    #: Resources deliberately excluded from capture, named so a reader sees them.
    excluded: tuple[str, ...] = ()
    version: int = MANIFEST_VERSION

    def as_dict(self) -> dict[str, Any]:
        return {
            "version": self.version,
            "manifest_id": self.manifest_id,
            "preview_id": self.preview_id,
            "operations": [dict(item) for item in self.operations],
            "scope": self.scope,
            "actor_id": self.actor_id,
            "device_id": self.device_id,
            "digest": self.digest,
            "reversibility": self.reversibility.value,
            "captured": list(self.captured),
            "excluded": list(self.excluded),
        }


#: Worst-first. A manifest summarises to the most severe of its operations.
_SEVERITY = (
    Reversibility.IRREVERSIBLE,
    Reversibility.UNKNOWN,
    Reversibility.PARTIALLY_REVERSIBLE,
    Reversibility.COMPENSATABLE,
    Reversibility.REVERSIBLE,
)


def build(
    *,
    preview_id: str,
    operations: list[dict[str, Any]],
    scope: str = "",
    actor_id: str = "",
    device_id: str = "",
    captured: tuple[str, ...] = (),
    excluded: tuple[str, ...] = (),
    manifest_id: str = "",
) -> Manifest:
    """Make a reviewable manifest for one preview's operations.

    The reversibility summary is the worst operation, because approving a manifest that
    deletes one file alongside three writes is approving a deletion. ``UNKNOWN`` outranks
    everything but ``IRREVERSIBLE``: an operation whose undo cost is not understood must
    not be summarised as though it were understood.
    """
    captured_set = set(captured)
    worst = Reversibility.REVERSIBLE
    for operation in operations:
        # A write's compensability depends on whether *its* target was captured.
        target = str(operation.get("path") or operation.get("target") or "")
        kind = reversibility_of(operation, original_captured=target in captured_set)
        if _SEVERITY.index(kind) < _SEVERITY.index(worst):
            worst = kind
    return Manifest(
        manifest_id=manifest_id or f"manifest_{digest_of(operations)[:12]}",
        preview_id=preview_id,
        operations=[dict(item) for item in operations],
        scope=scope,
        actor_id=actor_id,
        device_id=device_id,
        digest=digest_of(operations),
        reversibility=worst,
        captured=tuple(captured),
        excluded=tuple(excluded),
    )


@dataclass(frozen=True)
class ApprovalCheck:
    ok: bool
    reason: str = ""

    def as_dict(self) -> dict[str, Any]:
        return {"ok": self.ok, "reason": self.reason}


def check_approval(
    manifest: Manifest, *, approval_digest: str, current_operations: list[dict[str, Any]] | None = None
) -> ApprovalCheck:
    """Whether an approval still authorises the operations now in hand.

    Three ways this fails, each named separately:

    * the approval does not match the manifest — approving one thing and applying
      another;
    * the operations changed since the manifest was built, even if the approval matches
      it — a stale manifest is a stale approval;
    * nothing was approved at all.

    The third case is checked first: an empty approval is not a wildcard, and treating
    it as one is how "no objection" becomes "permission".
    """
    if not approval_digest:
        return ApprovalCheck(False, "no approval was recorded for this manifest")
    if approval_digest != manifest.digest:
        return ApprovalCheck(
            False,
            "the approval is for different content than this manifest; "
            "the reviewed operations changed after it was given",
        )
    if current_operations is not None and digest_of(current_operations) != manifest.digest:
        return ApprovalCheck(
            False,
            "the operations changed since the manifest was built, so the approval is stale",
        )
    return ApprovalCheck(True, "")


__all__ = [
    "MANIFEST_VERSION",
    "ApprovalCheck",
    "Manifest",
    "Reversibility",
    "build",
    "check_approval",
    "digest_of",
    "reversibility_of",
]


#: Lifecycle states an operation passes through. Persisted *before* dispatch as well as
#: after, because the interesting case is the process dying mid-operation: a state
#: written only on completion cannot describe that.
LIFECYCLE = (
    "pending", "authorized", "dispatching", "dispatched",
    "observing", "verified", "failed", "partially_applied",
    "interrupted", "uncertain", "compensated", "compensation_failed",
)

#: States in which the operation's effect may or may not have happened. These must
#: never be retried blindly: a second dispatch could double the effect.
UNCERTAIN = frozenset({"dispatching", "dispatched", "observing", "interrupted", "uncertain"})


@dataclass(frozen=True)
class FreshnessCheck:
    ok: bool
    reason: str = ""
    #: What was expected versus found, when the check could read both. Kept so a
    #: rejection explains itself rather than saying "stale".
    expected: str = ""
    found: str = ""

    def as_dict(self) -> dict[str, Any]:
        return {"ok": self.ok, "reason": self.reason,
                "expected": self.expected, "found": self.found}


def check_freshness(
    manifest: Manifest,
    *,
    current_operations: list[dict[str, Any]],
    scope_matches: bool = True,
    device_matches: bool = True,
) -> FreshnessCheck:
    """Whether a reviewed manifest still describes the world it was reviewed against.

    Every input is something that can change between preview and apply: the operations
    themselves, the project they belong to, the device they target. A manifest is
    rejected when any disagree — and the rejection does **not** rebuild the manifest
    and carry the old approval forward, which would be approving content nobody read.

    An approval is also checked for expiry by the caller, which holds the clock; this
    function deliberately does not guess at time.
    """
    if not scope_matches:
        return FreshnessCheck(False, "the project or scope changed since the preview")
    if not device_matches:
        return FreshnessCheck(False, "the target device changed since the preview")
    current = digest_of(current_operations)
    if current != manifest.digest:
        return FreshnessCheck(
            False,
            "the operations changed since the preview; re-preview and approve again",
            expected=manifest.digest[:16],
            found=current[:16],
        )
    return FreshnessCheck(True, "")


@dataclass
class JournalEntry:
    """One operation's durable record: what it was, what it did, what could undo it.

    ``before`` holds the captured prior content, when the manifest captured it. It is
    the only thing that makes compensation possible, so a compensation request without
    it is refused rather than attempted from a guess.
    """

    manifest_id: str
    operation: dict[str, Any]
    state: str = "pending"
    execution_id: str = ""
    before: str | None = None
    after: str | None = None
    compensable: bool = False

    def __post_init__(self) -> None:
        if self.state not in LIFECYCLE:
            raise ValueError(f"unknown lifecycle state {self.state!r}")

    def as_dict(self) -> dict[str, Any]:
        return {
            "manifest_id": self.manifest_id,
            "operation": dict(self.operation),
            "state": self.state,
            "execution_id": self.execution_id,
            "before": self.before,
            "after": self.after,
            "compensable": self.compensable,
        }


def may_retry(entry: JournalEntry) -> bool:
    """Whether an operation in this state may be dispatched again.

    Only a state that positively establishes nothing happened qualifies. An
    ``uncertain`` operation may have applied, and re-running it could double a side
    effect — the one thing a journal exists to prevent. Recovery for those is
    reconciliation against the actual resource, not a second dispatch.
    """
    return entry.state in {"pending", "authorized", "failed"}


def check_compensation(
    entry: JournalEntry,
    *,
    current_content: str | None,
    original_available: bool,
) -> ApprovalCheck:
    """Whether compensation may proceed, given what the resource looks like now.

    The check that matters is the third one: if the file no longer matches what this
    operation wrote, something else has changed it since, and restoring the original
    would destroy that change. That is a conflict to report, not a rollback to perform —
    silently overwriting someone's newer work is worse than leaving the operation
    uncompensated.
    """
    if not entry.compensable:
        return ApprovalCheck(False, "this operation was recorded as not compensable")
    if not original_available or entry.before is None:
        return ApprovalCheck(False, "the prior content was not captured, so there is nothing to restore")
    if entry.after is not None and current_content != entry.after:
        return ApprovalCheck(
            False,
            "the resource changed after this operation, so compensation would overwrite "
            "that change; this is a conflict for a person to resolve",
        )
    return ApprovalCheck(True, "")


__all__ += [
    "LIFECYCLE",
    "UNCERTAIN",
    "FreshnessCheck",
    "JournalEntry",
    "check_compensation",
    "check_freshness",
    "may_retry",
]


def from_preview(
    record: Any,
    *,
    project_id: str = "",
    device_id: str = "",
    mission_id: str = "",
    actor_id: str = "",
) -> Manifest:
    """A manifest for one real ParallelWorld preview.

    Built *from the preview's own record* rather than from a caller's description of
    it: ``record.operations`` is what will be applied, and ``record.before`` is what was
    actually captured. Reconstructing either from a request would let a manifest
    describe an operation set that differs from the one previewed.

    Which resources count as captured comes from the record too. A modification
    preview snapshots the workspace it read, so a write's original bytes are genuinely
    available; a create's target was absent, so there is nothing to restore and its
    undo is simply to remove the file.

    The scope travels with the manifest so freshness can check the *project* as well
    as the operations — applying a preview against a different project than the one
    reviewed is a change nobody approved.
    """
    operations = list(getattr(record, "operations", ()) or ())
    before = getattr(record, "before", {}) or {}
    # The snapshot captured every file the preview considered, and those are exactly
    # the ones a write or move could restore.
    captured = tuple(sorted(str(path) for path in before))
    return build(
        preview_id=str(getattr(record, "preview_id", "")),
        operations=operations,
        scope=project_id or str(getattr(record, "scope", "") or ""),
        actor_id=actor_id or str(getattr(record, "actor_id", "") or ""),
        captured=captured,
        excluded=tuple(str(item) for item in getattr(record, "skipped", ()) or ()),
        manifest_id=(
            f"manifest_{mission_id}_{getattr(record, 'preview_id', '')}"
            if mission_id
            else ""
        ),
        # Recorded so a receipt can name the device whose workspace was reviewed.
        device_id=device_id,
    )


__all__ += ["from_preview"]
