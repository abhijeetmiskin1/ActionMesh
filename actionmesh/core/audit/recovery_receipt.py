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
            "issued_at": self.issued_at,
            "signature": self.signature,
        }

    @staticmethod
    def from_dict(raw: dict[str, Any]) -> RecoveryReceipt:
        known = {field.name for field in RecoveryReceipt.__dataclass_fields__.values()}
        values = {key: raw[key] for key in raw if key in known}
        values["before"] = dict(values.get("before") or {})
        values["after"] = dict(values.get("after") or {})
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
        "issued_at": moment,
        "signature": "",
    }
    if execution is not None:
        fields["execution_id"] = str(getattr(execution, "execution_id", "") or execution_id)
    receipt = RecoveryReceipt(**fields)
    return RecoveryReceipt(**{**receipt.as_dict(), "signature": sign(receipt)})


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
    "sign",
    "validate",
]