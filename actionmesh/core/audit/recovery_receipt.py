"""Recovery receipts — the binding of what was proposed, approved, done and observed.

An execution receipt (``actionmesh.core.audit.receipt``) states what one execution
returned. A recovery receipt answers a wider question, because a repair spans more than
one execution: it was proposed with arguments, approved by a person (or by a bounded
preauthorisation), reserved against a budget, dispatched, and then judged by an
independent observation. A receipt that bound only the execution would leave the
mission, the incident, the approval and the after-state unattributable.

Three properties are structural, and they mirror the execution receipt on purpose:

* **It binds the observation, not the executor's claim.** ``before`` and ``after`` are
  the mission's own observations. The receipt records a verdict, never the execution's
  own success — a receipt that said "recovered because the command exited 0" would be
  the executor certifying itself.
* **It binds the proposal.** The digest over the action and its arguments is part of the
  material, so a receipt cannot describe an approval that was granted for different
  arguments.
* **It is checkable without the signing key.** As with the execution receipt, the digest
  is an unkeyed SHA-256 in this build: it proves integrity since issue, not authorship.
  A deployment needing authorship swaps :func:`sign` for an HMAC or a KMS key; the
  shape does not change.

A receipt is issued **only** from records that exist. A missing execution id or a
missing after-observation is reported as a reason, never filled in: a fabricated binding
is worse than no receipt, because it looks like evidence.
"""

from __future__ import annotations

import json
from dataclasses import dataclass, field
from hashlib import sha256
from typing import Any

#: Bumped when the digest material changes, so an old receipt still checks under the
#: version it was issued at rather than silently failing.
RECOVERY_RECEIPT_VERSION = 1


def _canonical(value: Any) -> str:
    return json.dumps(value, sort_keys=True, separators=(",", ":"), ensure_ascii=False,
                      default=str)


@dataclass(frozen=True)
class RecoveryReceipt:
    """One checkable statement about one recovery attempt."""

    receipt_id: str
    version: int
    mission_id: str
    objective: str
    actor_id: str
    project_id: str
    device_id: str
    resource: str
    #: The incident or fault the proposal answered, when one was attributed.
    incident: str
    fault: str
    proposal_id: str
    proposal_digest: str
    action_type: str
    #: The approval that authorised it, and the action it named. Empty for a
    #: preauthorised bounded repair, which is a fact the receipt records rather than
    #: hides.
    approval_id: str
    approval_action_id: str
    reservation: str
    execution_id: str
    #: The budget after the attempt: what was spent, and of what ceiling.
    repairs_spent: int
    repairs_ceiling: int
    #: The independent observations that bracket the attempt, as the mission recorded
    #: them, and the verdict the after-observation produced.
    before: dict[str, Any] = field(default_factory=dict)
    after: dict[str, Any] = field(default_factory=dict)
    verdict: str = ""
    outcome: str = ""
    #: Provenance: what this attempt *directly* repaired versus what merely came back
    #: because a dependency did. A receipt must never imply a downstream resource
    #: repaired itself when it was only restored indirectly, so these are distinct and
    #: default to "unknown" (empty) rather than being filled in optimistically.
    #: ``directly_repaired`` is the resource this attempt's action named, when the
    #: after-observation shows it healthy. ``restored_indirectly`` names resources the
    #: observer saw become healthy that this attempt did not act on.
    directly_repaired: tuple[str, ...] = ()
    restored_indirectly: tuple[str, ...] = ()
    observed_unchanged: tuple[str, ...] = ()
    not_observed: tuple[str, ...] = ()
    issued_at: str = ""
    signature: str = ""

    def as_dict(self) -> dict[str, Any]:
        return {
            "receipt_id": self.receipt_id,
            "version": self.version,
            "mission_id": self.mission_id,
            "objective": self.objective,
            "actor_id": self.actor_id,
            "project_id": self.project_id,
            "device_id": self.device_id,
            "resource": self.resource,
            "incident": self.incident,
            "fault": self.fault,
            "proposal_id": self.proposal_id,
            "proposal_digest": self.proposal_digest,
            "action_type": self.action_type,
            "approval_id": self.approval_id,
            "approval_action_id": self.approval_action_id,
            "reservation": self.reservation,
            "execution_id": self.execution_id,
            "repairs_spent": self.repairs_spent,
            "repairs_ceiling": self.repairs_ceiling,
            "before": dict(self.before),
            "after": dict(self.after),
            "verdict": self.verdict,
            "outcome": self.outcome,
            "directly_repaired": list(self.directly_repaired),
            "restored_indirectly": list(self.restored_indirectly),
            "observed_unchanged": list(self.observed_unchanged),
            "not_observed": list(self.not_observed),
            "issued_at": self.issued_at,
            "signature": self.signature,
        }

    @staticmethod
    def from_dict(raw: dict[str, Any]) -> RecoveryReceipt:
        known = {field.name for field in RecoveryReceipt.__dataclass_fields__.values()}
        values = {key: raw[key] for key in raw if key in known}
        values["before"] = dict(values.get("before") or {})
        values["after"] = dict(values.get("after") or {})
        for name in ("directly_repaired", "restored_indirectly",
                     "observed_unchanged", "not_observed"):
            values[name] = tuple(str(item) for item in (values.get(name) or ()))
        values["version"] = int(values.get("version") or RECOVERY_RECEIPT_VERSION)
        values["repairs_spent"] = int(values.get("repairs_spent") or 0)
        values["repairs_ceiling"] = int(values.get("repairs_ceiling") or 0)
        return RecoveryReceipt(**values)


def _material(receipt: RecoveryReceipt) -> str:
    """Every field except the signature, canonically ordered."""
    body = receipt.as_dict()
    body.pop("signature", None)
    return _canonical(body)


def sign(receipt: RecoveryReceipt) -> str:
    """The digest over a receipt's own fields. Detects a change after issue."""
    return sha256(_material(receipt).encode("utf-8")).hexdigest()


def _receipt_id(mission_id: str, attempt_id: str, issued_at: str) -> str:
    return "rr_" + sha256(f"{mission_id}:{attempt_id}:{issued_at}".encode()).hexdigest()[:16]


class MissingRecord(ValueError):
    """A receipt was asked for from an attempt that does not establish one."""


def _settled_states() -> frozenset[str]:
    return frozenset({
        "recovered", "failed", "unknown", "interrupted", "escalated", "cancelled",
    })


def _direct_resources(
    mission: Any, attempt: dict[str, Any], after: dict[str, Any]
) -> tuple[str, ...]:
    """The resource(s) this attempt's action acted on, when the outcome shows them well.

    Direct repair is only claimed when the independent after-observation says the
    condition holds. A failed attempt repaired nothing directly, and a receipt that
    named its resource anyway would assert a repair the observation contradicts.
    """
    resource = str(attempt.get("resource") or "")
    if not resource:
        resources = getattr(mission, "resources", ()) or ()
        resource = str(resources[0]) if resources else ""
    if not resource:
        return ()
    verdict = str(after.get("verdict") or "") if isinstance(after, dict) else ""
    return (resource,) if verdict == "met" else ()


def _not_observed_resources(mission: Any, attempt: dict[str, Any]) -> tuple[str, ...]:
    """Mission resources this attempt did not act on, so its receipt makes no claim.

    Listing them as "not observed" rather than omitting them is the point: a reader can
    see the mission covers resources this receipt says nothing about, instead of assuming
    the receipt's single resource was the whole story.
    """
    acted = str(attempt.get("resource") or "")
    resources = [str(item) for item in (getattr(mission, "resources", ()) or ())]
    return tuple(item for item in resources if item and item != acted)


def build(
    *,
    mission: Any,
    attempt: dict[str, Any],
    execution: Any = None,
    approval: dict[str, Any] | None = None,
    issued_at: str = "",
) -> RecoveryReceipt:
    """Assemble a receipt for one settled attempt, or say why one cannot be made.

    ``attempt`` is the stored row (:meth:`MissionStore.attempts_for`). ``execution`` is
    the engine's record when one is reachable. ``approval`` is the stored action binding,
    which names the person's decision. Raising :class:`MissingRecord` for a hollow
    attempt is deliberate: a caller must not be handed a receipt whose fields were left
    empty and then treat it as evidence.
    """
    state = str(attempt.get("state") or "")
    if state not in _settled_states():
        raise MissingRecord(
            f"attempt {attempt.get('attempt_id')!r} is {state!r}, not settled; a receipt "
            "records an outcome, and this one is still in progress"
        )
    after = attempt.get("after") or {}
    before = attempt.get("before") or {}
    if state in {"recovered", "failed"} and not after:
        raise MissingRecord(
            f"attempt {attempt.get('attempt_id')!r} has no after-observation, so its "
            "outcome cannot be attributed to an independent reading"
        )
    proposal_digest = str(attempt.get("proposal_digest") or "")
    if not proposal_digest:
        raise MissingRecord("the attempt records no proposal digest to bind the approval to")
    execution_id = str(attempt.get("execution_id") or "")
    approval = approval or {}
    moment = issued_at or str(attempt.get("updated_at") or "")
    fields: dict[str, Any] = {
        "receipt_id": _receipt_id(
            str(mission.mission_id), str(attempt.get("attempt_id") or ""), moment
        ),
        "version": RECOVERY_RECEIPT_VERSION,
        "mission_id": str(mission.mission_id),
        "objective": str(getattr(mission, "objective", "")),
        "actor_id": str(getattr(mission, "actor_id", "")),
        "project_id": str(getattr(mission, "project_id", "")),
        "device_id": str(getattr(mission, "device_id", "") or approval.get("device_id") or ""),
        "resource": str(approval.get("resource") or (
            mission.resources[0] if getattr(mission, "resources", ()) else ""
        )),
        "incident": str(attempt.get("incident") or ""),
        "fault": str(attempt.get("fault") or (before.get("fault") if isinstance(before, dict) else "") or ""),
        "proposal_id": str(attempt.get("proposal_id") or ""),
        "proposal_digest": proposal_digest,
        "action_type": str(attempt.get("action_type") or ""),
        "approval_id": str(approval.get("action_id") or ""),
        "approval_action_id": str(approval.get("action_id") or ""),
        "reservation": str(attempt.get("attempt_id") or ""),
        "execution_id": execution_id,
        "repairs_spent": int(getattr(mission, "repairs", 0) or 0),
        "repairs_ceiling": int(getattr(mission, "max_repairs", 0) or 0),
        "before": dict(before) if isinstance(before, dict) else {},
        "after": dict(after) if isinstance(after, dict) else {},
        "verdict": str(after.get("verdict") or "") if isinstance(after, dict) else "",
        "outcome": state,
        "directly_repaired": _direct_resources(mission, attempt, after),
        "restored_indirectly": (),
        "observed_unchanged": (),
        "not_observed": _not_observed_resources(mission, attempt),
        "issued_at": moment,
        "signature": "",
    }
    if execution is not None:
        fields["execution_id"] = str(getattr(execution, "execution_id", "") or execution_id)
    receipt = RecoveryReceipt(**fields)
    signed = RecoveryReceipt.from_dict({**receipt.as_dict(), "signature": sign(receipt)})
    return signed


def _settled_row(store: Any, mission: Any, attempt: dict[str, Any]) -> dict[str, Any]:
    """The stored row for a settled attempt, including the after-observation.

    ``reconcile_attempts`` reads its attempts from ``unresolved_attempts``, which selects
    only the in-flight columns: it carries no proposal digest and no after-observation.
    A receipt built from that row would be refused, correctly, so the attempt is re-read
    from the store after it was settled. When the store cannot answer — or has no such
    finder — the attempt as given is used, and ``build`` refuses it if it is hollow.
    """
    attempt_id = str(attempt.get("attempt_id") or "")
    mission_id = str(getattr(mission, "mission_id", "") or "")
    finder = getattr(store, "attempts_for", None)
    if not attempt_id or not mission_id or not callable(finder):
        return dict(attempt)
    try:
        rows = list(finder(mission_id, limit=100))
    except TypeError:
        try:
            rows = list(finder(mission_id))
        except Exception:
            return dict(attempt)
    except Exception:
        return dict(attempt)
    for row in rows:
        if str(row.get("attempt_id") or "") == attempt_id:
            merged = dict(attempt)
            merged.update(row)
            return merged
    return dict(attempt)


def _binding(store: Any, attempt: dict[str, Any]) -> dict[str, Any] | None:
    """The stored decision that named this attempt's action, when one is reachable."""
    action_id = str(attempt.get("action_id") or "")
    look = getattr(store, "action_binding", None)
    if not action_id or not callable(look):
        return None
    try:
        binding = look(action_id)
    except Exception:
        return None
    return binding if isinstance(binding, dict) else None


def _already_recorded(audit: Any, receipt_id: str) -> bool:
    """Whether the chain already holds an entry for this receipt id.

    Idempotency is by ``subject``: every receipt is appended with the receipt id as its
    subject, and the receipt id is derived deterministically from the mission, the
    attempt and its settled timestamp. So two calls for the same settled attempt name
    the same record. The check scans the chain (newest first) rather than keeping a
    process-local set, because a restart between calls would empty that set and let a
    duplicate through — the chain is the only durable memory of what was recorded.
    """
    receipts = getattr(audit, "records", None)
    if receipts is None:
        return False
    try:
        for record in reversed(receipts):
            if (getattr(record, "kind", "") == "receipt"
                    and getattr(record, "subject", "") == receipt_id):
                return True
    except TypeError:
        return False
    return False


def record_settled_receipt(
    store: Any,
    *,
    audit: Any,
    mission: Any,
    attempt: dict[str, Any],
    execution: Any = None,
    approval: dict[str, Any] | None = None,
    now: float | None = None,
) -> str:
    """Append one settled attempt's receipt to the audit chain; return its id.

    A recovery receipt is only evidence if it is durable and append-only. The GET route
    can rebuild one from stored rows, but a rebuilt receipt is not tamper-evident — it
    is derived on demand. This writes the receipt into the hash-chained log once, at the
    moment the attempt becomes settled, so later tampering with the attempt store breaks
    the binding instead of silently changing what the receipt says.

    It is deliberately forgiving. An attempt that does not establish a receipt (no
    after-observation, no proposal digest, not settled) yields ``""`` and no entry: a
    hollow receipt is worse than none. A store or audit failure is swallowed too, because
    a completed repair must not become an error after its effect already landed.

    The digest in the receipt detects modification after issue; it does not prove who
    issued it (``sign`` is an unkeyed SHA-256 in this build).
    """
    try:
        full = _settled_row(store, mission, attempt)
        if approval is None:
            approval = _binding(store, full)
        receipt = build(
            mission=mission,
            attempt=full,
            execution=execution,
            approval=approval,
            issued_at=str(now) if now is not None else "",
        )
    except MissingRecord:
        return ""
    except Exception:
        return ""
    try:
        if _already_recorded(audit, receipt.receipt_id):
            return receipt.receipt_id
        audit.append(
            kind="receipt",
            actor=str(getattr(mission, "actor_id", "") or "system"),
            subject=receipt.receipt_id,
            result=receipt.outcome,
            payload={
                "event_type": "recovery.receipt",
                "receipt_schema_version": RECOVERY_RECEIPT_VERSION,
                "receipt": receipt.as_dict(),
            },
        )
    except Exception:
        return ""
    return receipt.receipt_id


@dataclass(frozen=True)
class ReceiptVerdict:
    ok: bool
    reason: str = ""

    def as_dict(self) -> dict[str, Any]:
        return {"ok": self.ok, "reason": self.reason}


def validate(receipt: RecoveryReceipt, *, expect_digest: str = "",
             expect_mission: str = "") -> ReceiptVerdict:
    """Check a receipt's integrity, and optionally that it describes what was expected."""
    if receipt.version != RECOVERY_RECEIPT_VERSION:
        return ReceiptVerdict(False, f"unsupported receipt version {receipt.version}")
    if not receipt.signature:
        return ReceiptVerdict(False, "the receipt carries no signature")
    if sign(receipt) != receipt.signature:
        return ReceiptVerdict(False, "the receipt was modified after it was issued")
    if expect_mission and receipt.mission_id != expect_mission:
        return ReceiptVerdict(
            False, f"the receipt is for mission {receipt.mission_id!r}, not {expect_mission!r}"
        )
    if expect_digest and receipt.proposal_digest != expect_digest:
        return ReceiptVerdict(False, "the receipt describes a different proposal")
    return ReceiptVerdict(True, "")


__all__ = [
    "RECOVERY_RECEIPT_VERSION",
    "MissingRecord",
    "ReceiptVerdict",
    "RecoveryReceipt",
    "build",
    "record_settled_receipt",
    "sign",
    "validate",
]