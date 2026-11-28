"""Execution receipts — a signed statement of what one run returned, for one device.

The audit chain records what the *system* decided. A receipt answers a narrower,
portable question: "this execution, on this device, returned this result — and here is
a digest you can check without trusting the log it came from."

Three properties make a receipt worth having, and each is a field rather than a
promise:

* **It binds the device.** A receipt for a run attributed to ``laptop-1`` must fail if
  the device identity is changed, so a result cannot be re-attributed to another
  machine after the fact.
* **It binds the result, not a summary of it.** ``result_digest`` covers the exact
  serialisation that was recorded, so an edited result breaks the receipt even if the
  edit is plausible.
* **It is checkable by someone who does not have the private signing key.** No key
  material is involved at all in this build — the digest is an unkeyed SHA-256 — so a
  receipt proves *integrity since signing* and not *authorship*. Calling it a signature
  would overstate it, and the docstring says so rather than letting a reader assume
  otherwise. A deployment that needs authorship would swap :func:`sign` for an HMAC or
  a KMS key; the shape of the receipt does not change.

What a receipt deliberately does **not** claim: that the effect happened. It states
what was returned. Verification of the effect is :mod:`actionmesh.core.verification`
and :mod:`actionmesh.voiceos.goalguard`; a receipt that said "verified" would be the
executor certifying its own work.
"""

from __future__ import annotations

import json
from dataclasses import dataclass
from hashlib import sha256
from typing import Any

#: Bumped when the digest material changes. A stored receipt names the version it was
#: made under, so an old receipt can still be checked rather than silently failing.
RECEIPT_VERSION = 1


def _canonical(value: Any) -> str:
    """Stable JSON for hashing: sorted keys, no whitespace, UTF-8 friendly."""
    return json.dumps(value, sort_keys=True, separators=(",", ":"), ensure_ascii=False)


def result_digest(result: Any) -> str:
    """The digest of a result as it will be recorded.

    ``result`` is the mapping an execution stored. Non-JSON values raise rather than
    being stringified into something that hashes differently on another platform: a
    receipt over an unknown serialisation would be a receipt over nothing.
    """
    return sha256(_canonical(result).encode("utf-8")).hexdigest()


def _material(
    *, version: int, execution_id: str, device_id: str, device_name: str,
    action_type: str, state: str, digest: str, issued_at: str,
) -> str:
    return _canonical({
        "version": version,
        "execution_id": execution_id,
        "device_id": device_id,
        "device_name": device_name,
        "action_type": action_type,
        "state": state,
        "result_digest": digest,
        "issued_at": issued_at,
    })


@dataclass(frozen=True)
class Receipt:
    """A checkable statement about one execution's result.

    Issued by :func:`issue`; checked by :func:`validate`. Never carries the result
    itself — only its digest — so a receipt can be logged, shown or handed on without
    moving content across a boundary.
    """

    execution_id: str
    device_id: str
    action_type: str
    state: str
    result_digest: str
    issued_at: str
    device_name: str = ""
    version: int = RECEIPT_VERSION
    signature: str = ""

    def as_dict(self) -> dict[str, Any]:
        return {
            "version": self.version,
            "execution_id": self.execution_id,
            "device_id": self.device_id,
            "device_name": self.device_name,
            "action_type": self.action_type,
            "state": self.state,
            "result_digest": self.result_digest,
            "issued_at": self.issued_at,
            "signature": self.signature,
        }

    @staticmethod
    def from_dict(raw: dict[str, Any]) -> Receipt:
        return Receipt(
            execution_id=str(raw.get("execution_id") or ""),
            device_id=str(raw.get("device_id") or ""),
            device_name=str(raw.get("device_name") or ""),
            action_type=str(raw.get("action_type") or ""),
            state=str(raw.get("state") or ""),
            result_digest=str(raw.get("result_digest") or ""),
            issued_at=str(raw.get("issued_at") or ""),
            version=int(raw.get("version") or RECEIPT_VERSION),
            signature=str(raw.get("signature") or ""),
        )


def sign(receipt: Receipt) -> str:
    """The digest over a receipt's own fields.

    Unkeyed on purpose — see the module docstring. It detects any change to the receipt
    after issue; it does not establish who issued it.
    """
    return sha256(
        _material(
            version=receipt.version,
            execution_id=receipt.execution_id,
            device_id=receipt.device_id,
            device_name=receipt.device_name,
            action_type=receipt.action_type,
            state=receipt.state,
            digest=receipt.result_digest,
            issued_at=receipt.issued_at,
        ).encode("utf-8")
    ).hexdigest()


def issue(
    *,
    execution_id: str,
    device_id: str,
    action_type: str,
    state: str,
    result: Any,
    issued_at: str,
    device_name: str = "",
) -> Receipt:
    """Make a receipt for one execution result. Pure: it reads nothing and stores nothing."""
    receipt = Receipt(
        execution_id=str(execution_id),
        device_id=str(device_id),
        device_name=str(device_name),
        action_type=str(action_type),
        state=str(state),
        result_digest=result_digest(result),
        issued_at=str(issued_at),
    )
    return Receipt(
        execution_id=receipt.execution_id,
        device_id=receipt.device_id,
        device_name=receipt.device_name,
        action_type=receipt.action_type,
        state=receipt.state,
        result_digest=receipt.result_digest,
        issued_at=receipt.issued_at,
        version=receipt.version,
        signature=sign(receipt),
    )


@dataclass(frozen=True)
class ReceiptVerdict:
    ok: bool
    reason: str = ""

    def as_dict(self) -> dict[str, Any]:
        return {"ok": self.ok, "reason": self.reason}


def validate(
    receipt: Receipt,
    *,
    result: Any = None,
    expect_device_id: str = "",
) -> ReceiptVerdict:
    """Check a receipt, and optionally the result and device it should describe.

    Three independent checks, each reported separately so a caller can tell a forged
    receipt from a mismatched one:

    * the signature recomputes — the receipt is internally intact;
    * when ``result`` is supplied, its digest matches — the result has not changed;
    * when ``expect_device_id`` is supplied, the device matches — the receipt has not
      been re-attributed.

    A version this build does not know is refused rather than guessed at: a receipt
    from a future format may cover fields this code would not check.
    """
    if receipt.version != RECEIPT_VERSION:
        return ReceiptVerdict(False, f"unsupported receipt version {receipt.version}")
    if not receipt.signature:
        return ReceiptVerdict(False, "the receipt carries no signature")
    if sign(receipt) != receipt.signature:
        return ReceiptVerdict(False, "the receipt was modified after it was issued")
    if expect_device_id and receipt.device_id != expect_device_id:
        return ReceiptVerdict(
            False,
            f"the receipt is for device {receipt.device_id!r}, not {expect_device_id!r}",
        )
    if result is not None and result_digest(result) != receipt.result_digest:
        return ReceiptVerdict(False, "the result does not match the receipt's digest")
    return ReceiptVerdict(True, "")


__all__ = [
    "RECEIPT_VERSION",
    "Receipt",
    "ReceiptVerdict",
    "issue",
    "result_digest",
    "sign",
    "validate",
]
