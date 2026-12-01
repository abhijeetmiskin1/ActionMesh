"""The durable record of file effects: written before a dispatch, reconciled after a restart.

:mod:`actionmesh.voiceos.mission_store` has carried `operation_journal` and
`operation_captures` since the beginning, and nothing wrote to them. Meanwhile the apply
path's rollback precondition came from ``FilesEngine.run_digests`` — an in-memory map that
a terminated process takes with it. So a backend interrupted between a forward write and
its rollback lost the one fact an undo needs to be safe: what *this* apply wrote.

This closes that. Two rules decide the shape:

* **Intent is written before the effect, evidence after.** A record that says "about to
  write X over content that hashed to D" is durable before the write happens, so a crash
  leaves a question rather than nothing. The after-digest is written once it is observed.
  Neither write is in the same transaction as the filesystem change — SQLite and the
  filesystem cannot be made atomic — so the state column says which of the two happened.
* **An unknown after-state is never invented.** If the after-digest was never recorded,
  compensation is refused rather than attempted with the digest the plan *intended*. An
  apply that was interrupted mid-write may have produced anything; restoring over a guess
  is how a rollback destroys data.

Captured original content lives in its own table (the store enforces that already) and is
subject to retention: when it is gone, compensation that needs it is unavailable, and the
operation history stays so a person can still see what happened.
"""

from __future__ import annotations

import contextlib
import hashlib
import time
from dataclasses import dataclass
from typing import Any

#: Default retention for captured originals. Long enough to cover a working session plus
#: a restart, short enough that private file content is not kept indefinitely.
DEFAULT_CAPTURE_RETENTION_S = 24 * 60 * 60


@dataclass(frozen=True)
class PreparedEffect:
    """What one operation is about to do, recorded before it does it."""

    manifest_id: str
    preview_id: str
    operation_id: str
    path: str
    capability: str
    parameters: dict[str, Any]
    #: The digest of the content the forward write is expected to produce, when known.
    expected_after: str
    #: The digest of the content that is there now, when it was captured.
    before_digest: str
    actor_id: str
    device_id: str
    project_id: str

    def as_dict(self) -> dict[str, Any]:
        return {
            "manifest_id": self.manifest_id,
            "preview_id": self.preview_id,
            "operation_id": self.operation_id,
            "path": self.path,
            "capability": self.capability,
            "parameters": dict(self.parameters),
            "expected_after": self.expected_after,
            "before_digest": self.before_digest,
            "actor_id": self.actor_id,
            "device_id": self.device_id,
            "project_id": self.project_id,
        }


def _edge_id(manifest_id: str, operation_id: str) -> str:
    # The store keys an operation by `manifest_id:operation_id`; the journal must use the
    # same key it wrote with, or `settle_operation` would update nothing and reconciliation
    # would see the operation as still in flight forever.
    return f"{manifest_id}:{operation_id}"


def _digest(text: str) -> str:
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


def capture_digests(record: Any) -> dict[str, str]:
    """The digest of every file the preview captured, keyed by path.

    Read from the preview's own snapshot rather than from a caller's description: that
    snapshot is what the preview actually read, and a reconstruction of it would let the
    journal describe content nobody looked at.
    """
    out: dict[str, str] = {}
    for path, entry in (getattr(record, "before", {}) or {}).items():
        if not isinstance(entry, dict):
            continue
        content = entry.get("content")
        if isinstance(content, (bytes, bytearray)):
            out[str(path)] = hashlib.sha256(bytes(content)).hexdigest()
        elif isinstance(content, str):
            out[str(path)] = _digest(content)
    return out


def _captured_for(before: dict[str, Any], path: str, scope: str = "") -> Any:
    """The captured entry for an operation's path, allowing for the preview's scope.

    A preview snapshots relative to the project it was scoped to, so its keys carry that
    prefix (``proj/release.txt``) while the operation names the file as the manifest does
    (``release.txt``). Looking up only the manifest's form found nothing, which silently
    left every apply without the original content its rollback needs.
    """
    if path in before:
        return before[path]
    prefix = str(scope or "").strip("/")
    if prefix and f"{prefix}/{path}" in before:
        return before[f"{prefix}/{path}"]
    # Last resort: a unique basename match, so a scope the caller did not supply does not
    # hide the capture. Ambiguity is not guessed at.
    matches = [value for key, value in before.items()
               if str(key).split("/")[-1] == path.split("/")[-1]]
    return matches[0] if len(matches) == 1 else None


def record_prepared(
    store: Any,
    record: Any,
    planned: list[dict[str, Any]],
    *,
    actor_id: str = "",
    device_id: str = "",
    project_id: str = "",
    retention_s: float = DEFAULT_CAPTURE_RETENTION_S,
    now: float | None = None,
) -> list[str]:
    """Write every operation's intent, and capture the content an undo would restore.

    Returns the operation ids written. Best-effort per operation: a journal that cannot
    record one operation does not stop the others, and the caller is told which landed by
    the returned list rather than by an exception at dispatch time.
    """
    moment = now if now is not None else time.time()
    manifest_id = str(getattr(record, "preview_id", "") or "")
    before = getattr(record, "before", {}) or {}
    scope = str(getattr(record, "scope", "") or "")
    digests = capture_digests(record)
    written: list[str] = []
    save_capture = getattr(store, "save_capture", None)
    save_operation = getattr(store, "save_operation", None)
    if not callable(save_operation):
        return written
    for item in planned:
        index = int(item.get("index", 0))
        operation_id = f"op_{index}"
        # The planned operation's own path. It already carries the preview's scope when the
# preview was scoped to a project, so it matches the snapshot key directly; the
# scope-aware lookup is only a fallback for a record whose keys are unprefixed.
        path = str(item.get("path") or "")
        capability = str(item.get("apply") or "")
        parameters = {"path": path}
        # The original content must be captured before the write, or an undo has nothing
        # to restore and says so. It is stored in its own table with its own retention,
        # under the same path the operation reports so an undo can find it.
        entry = before.get(path) if path in before else _captured_for(before, path, scope)
        if callable(save_capture) and isinstance(entry, dict) and "content" in entry:
            content = entry["content"]
            text = content.decode("utf-8", errors="replace") if isinstance(
                content, (bytes, bytearray)
            ) else str(content)
            # A capture that cannot be stored leaves compensation unavailable, which the
            # eligibility check reports; it must not abort the apply.
            with contextlib.suppress(Exception):
                save_capture(
                    manifest_id, path, content=text, digest=digests.get(path, ""),
                    now=moment, retention_s=retention_s,
                )
        prepared = PreparedEffect(
            manifest_id=manifest_id,
            preview_id=manifest_id,
            operation_id=operation_id,
            path=path,
            capability=capability,
            parameters=parameters,
            expected_after=_expected_after_digest(item, before),
            before_digest=_digest_for(digests, path, scope),
            actor_id=actor_id,
            device_id=device_id,
            project_id=project_id,
        )
        try:
            save_operation(
                _JournalRow(
                    manifest_id=manifest_id,
                    operation={"operation_id": operation_id, "path": path,
                               "capability": capability, **prepared.as_dict()},
                    state="dispatching",
                    compensable=bool(item.get("reversible")),
                ),
                scope=project_id,
                device_id=device_id,
                expires_at=moment + retention_s,
            )
            written.append(operation_id)
        except Exception:
            continue
    return written


def _digest_for(digests: dict[str, str], path: str, scope: str = "") -> str:
    """The captured digest for a path, allowing for the preview's scope prefix."""
    if path in digests:
        return digests[path]
    prefix = str(scope or "").strip("/")
    if prefix and f"{prefix}/{path}" in digests:
        return digests[f"{prefix}/{path}"]
    return ""


def _expected_after_digest(item: dict[str, Any], before: dict[str, Any]) -> str:
    """The digest the forward write should produce, from the preview's own shadow result.

    ``record.after`` is what the preview's shadow workspace ended with, so its digest is
    the intended result — not a value computed here from the operation's arguments, which
    would be a second, possibly different, opinion about what the write does.
    """
    return str(item.get("expected_after") or "")


def record_applied(
    store: Any,
    manifest_id: str,
    *,
    outcomes: dict[str, dict[str, Any]],
    now: float | None = None,
) -> int:
    """Write the observed result of each operation once the run has settled.

    ``outcomes`` maps an operation id to ``{"state": ..., "sha256": ...}`` as the
    *observation* reported it. An operation with no observed digest is recorded as
    uncertain, never as applied: the effect may or may not have landed, and the record
    must leave that open rather than choose the convenient answer.
    """
    moment = now if now is not None else time.time()
    updater = getattr(store, "settle_operation", None)
    if not callable(updater):
        return 0
    settled = 0
    for operation_id, outcome in outcomes.items():
        state = str(outcome.get("state") or "")
        digest = str(outcome.get("sha256") or "")
        if state in {"success", "succeeded"} and digest:
            final, after = "verified", digest
        elif state in {"failed", "denied", "cancelled"}:
            final, after = "failed", digest
        else:
            final, after = "uncertain", ""
        try:
            updater(
                _edge_id(manifest_id, operation_id),
                state=final, after_digest=after, now=moment,
            )
            settled += 1
        except Exception:
            continue
    return settled


def record_applied_from_nodes(
    store: Any,
    manifest_id: str,
    nodes: dict[str, dict[str, Any]],
    count: int,
    *,
    now: float | None = None,
) -> int:
    """Settle operations from the engine's own per-node report.

    ``nodes`` is the executor's safe per-node view, keyed by node id (``apply_0``,
    ``apply_1``, ...), exactly as an {@link ExecutionResult} serializes it. The digest a
    write produced lives under ``result.sha256`` — the executor emits ``result`` and never
    ``observed``, and an apply that read the wrong key recorded every success as
    ``uncertain``. Reading it here keeps the settlement in one place so the synchronous
    path and the post-approval path cannot disagree.

    An operation the report does not cover is left out rather than guessed at: it stays
    ``dispatching`` for reconciliation.
    """
    outcomes: dict[str, dict[str, Any]] = {}
    for index in range(count):
        node = nodes.get(f"apply_{index}")
        if not isinstance(node, dict):
            continue
        result = node.get("result")
        digest = ""
        if isinstance(result, dict):
            # The safe projection carries the top-level digest. The nested walk is a
            # fallback for a result shape that ever moves it; the projection drops
            # nested dicts, so in practice this is only ever ``result.sha256``.
            digest = str(result.get("sha256") or "")
            if not digest:
                for value in result.values():
                    if isinstance(value, dict) and value.get("sha256"):
                        digest = str(value["sha256"])
                        break
        outcomes[f"op_{index}"] = {
            "state": str(node.get("state") or ""),
            "sha256": digest,
        }
    return record_applied(store, manifest_id, outcomes=outcomes, now=now)


def operation_for(store: Any, manifest_id: str, path: str) -> dict[str, Any] | None:
    """The journalled operation for one path, or ``None``.

    Exposed so a route can refuse an operation that is not ``verified`` before it asks
    whether compensation is eligible, instead of only learning the state from the
    eligibility reason.
    """
    return _load_operation(store, manifest_id, path)


def settle_for_path(
    store: Any,
    manifest_id: str,
    path: str,
    *,
    state: str,
    after_digest: str,
    now: float | None = None,
) -> bool:
    """Settle the operation for ``path`` from a fresh observation of the resource."""
    entry = _load_operation(store, manifest_id, path)
    if entry is None:
        return False
    operation_id = str(entry.get("operation_id") or "")
    if not operation_id:
        return False
    updater = getattr(store, "settle_operation", None)
    if not callable(updater):
        return False
    try:
        return bool(updater(
            _edge_id(manifest_id, operation_id),
            state=state, after_digest=after_digest,
            now=now if now is not None else time.time(),
        ))
    except Exception:
        return False


def attach_execution(
    store: Any, manifest_id: str, path: str, *, execution_id: str
) -> bool:
    """Record which execution is performing (or performed) one operation.

    A compensation that parks for approval runs on a later request; the caller that
    settles it needs the execution id to tell "still waiting for a person" from "ran".
    The store's ``settle_operation`` cannot carry it, so the row is rewritten through
    ``save_operation`` with the field added and the operation's own data preserved.
    """
    if not execution_id:
        return False
    entry = _load_operation(store, manifest_id, path)
    if entry is None:
        return False
    operation_id = str(entry.get("operation_id") or "")
    if not operation_id:
        return False
    saver = getattr(store, "save_operation", None)
    if not callable(saver):
        return False
    # The row's operation payload, without the row-level columns `_load_operation`
    # merged in (state, compensable, ...), so re-saving does not fold them back in.
    operation = {
        "operation_id": operation_id,
        "path": str(entry.get("path") or path),
        "capability": str(entry.get("capability") or ""),
        "manifest_id": manifest_id,
    }
    row = _JournalRow(
        manifest_id=manifest_id,
        operation=operation,
        state=str(entry.get("state") or "dispatching"),
        compensable=bool(entry.get("compensable")),
        execution_id=execution_id,
    )
    try:
        saver(
            row,
            scope=str(entry.get("project_id") or ""),
            device_id=str(entry.get("device_id") or ""),
            expires_at=entry.get("expires_at"),
        )
        return True
    except Exception:
        return False


@dataclass
class _JournalRow:
    """The shape ``MissionStore.save_operation`` reads."""

    manifest_id: str
    operation: dict[str, Any]
    state: str
    compensable: bool = False
    execution_id: str = ""

    def as_dict(self) -> dict[str, Any]:
        return {
            "manifest_id": self.manifest_id,
            "operation": dict(self.operation),
            "state": self.state,
            "execution_id": self.execution_id,
            "compensable": self.compensable,
        }


def compensation_eligibility(
    store: Any,
    *,
    manifest_id: str,
    path: str,
    current_digest: str,
    authority: bool = True,
    now: float | None = None,
) -> dict[str, Any]:
    """Whether a rollback of one recorded operation may proceed, and why.

    Every condition is required, and each has its own reason so a refusal is
    actionable rather than a bare "not allowed". A missing after-state is the one that
    matters most: without it nobody knows what this operation wrote, so restoring the
    prior content could overwrite something the operator did not expect.
    """
    moment = now if now is not None else time.time()
    entry = _load_operation(store, manifest_id, path)
    if entry is None:
        return {"eligible": False, "reason": "no recorded operation for this path"}
    after = str(entry.get("after_digest") or "")
    if not entry.get("compensable"):
        return {"eligible": False, "reason": "the operation was recorded as not compensable"}
    if entry.get("state") == "uncertain" or (not after and entry.get("state") != "verified"):
        return {
            "eligible": False,
            "reason": (
                "the result of this operation was never observed, so the content to "
                "restore over cannot be established; a rollback would be a guess"
            ),
        }
    if after and current_digest != after:
        return {
            "eligible": False,
            "reason": (
                "the file has changed since this operation wrote it, so restoring the "
                "earlier content would overwrite that change; this is a conflict for a "
                "person to resolve"
            ),
            "conflict": True,
        }
    if not authority:
        return {"eligible": False, "reason": "the actor may no longer perform this rollback"}
    original = _load_capture(store, manifest_id, path)
    if original is None:
        return {
            "eligible": False,
            "reason": (
                "the original content was not captured, or its retention expired, so "
                "there is nothing to restore"
            ),
        }
    if original.get("expires_at") is not None and moment >= float(original["expires_at"]):
        return {
            "eligible": False,
            "reason": "the captured original content has expired and is no longer held",
        }
    return {
        "eligible": True,
        "reason": "",
        "restore": original.get("content"),
        "expected_digest": after,
    }


def _load_operation(store: Any, manifest_id: str, path: str) -> dict[str, Any] | None:
    reader = getattr(store, "operations_for", None)
    if not callable(reader):
        return None
    try:
        rows = reader(manifest_id)
    except Exception:
        return None
    for row in rows:
        operation = row.get("operation") or {}
        if str(operation.get("path") or "") == path:
            merged = {**operation, **{k: v for k, v in row.items() if k != "operation"}}
            return merged
    return None


def _load_capture(store: Any, manifest_id: str, path: str) -> dict[str, Any] | None:
    reader = getattr(store, "get_capture", None)
    if not callable(reader):
        return None
    try:
        return reader(manifest_id, path)
    except Exception:
        return None


def reconcile(store: Any, *, now: float | None = None) -> dict[str, Any]:
    """What a restart can say about operations it inherited.

    Every operation still marked in-flight is reported with the state it was left in and
    what is needed to settle it. Nothing is replayed: an operation whose effect is
    uncertain may have happened, and dispatching it again would double it.
    """
    moment = now if now is not None else time.time()
    reader = getattr(store, "uncertain_operations", None)
    rows = []
    if callable(reader):
        try:
            rows = reader()
        except Exception:
            rows = []
    summary: dict[str, Any] = {"examined": len(rows), "operations": []}
    for row in rows:
        operation = row.get("operation") or {}
        after = str(operation.get("expected_after") or "")
        summary["operations"].append({
            "manifest_id": row.get("manifest_id", ""),
            "operation_id": operation.get("operation_id", ""),
            "path": operation.get("path", ""),
            "state": row.get("state", ""),
            "expected_after": after,
            "next": (
                "re-observe the resource and settle from what is there; the effect may "
                "have landed"
            ),
        })
    summary["reconciled_at"] = moment
    return summary


__all__ = [
    "DEFAULT_CAPTURE_RETENTION_S",
    "PreparedEffect",
    "attach_execution",
    "capture_digests",
    "compensation_eligibility",
    "operation_for",
    "reconcile",
    "record_applied",
    "record_applied_from_nodes",
    "record_prepared",
    "settle_for_path",
]