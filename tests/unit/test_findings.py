"""A-01 — findings may influence planning; they may never become authority.

The property under test is the separation: a finding is structured data a planner can
*use*, and the eligibility check is what keeps a specialist's proposal from skipping
the registry, the risk model or the approval gate.
"""

from __future__ import annotations

import unittest

from actionmesh.protocol.models import ActionDefinition, RiskLevel
from actionmesh.voiceos.findings import (
    Confidence,
    Finding,
    FindingStatus,
    ProposedAction,
    eligible_proposal,
)


def _known(name: str) -> bool:
    # Includes a CRITICAL capability, so the critical rule is tested separately from
    # the "unregistered" rule.
    return name in {"device.process.list", "device.app.launch_native", "device.process.stop"}


def _definition(name: str) -> ActionDefinition | None:
    risk = (
        RiskLevel.CRITICAL
        if name == "device.process.stop"
        else RiskLevel.LOW
    )
    return ActionDefinition(name=name, risk_level=risk) if _known(name) else None


class TestEligibilityIsAboutAuthority(unittest.TestCase):
    def test_a_registered_read_is_eligible(self) -> None:
        verdict = eligible_proposal(
            ProposedAction("device.process.list"), known=_known, definition_for=_definition
        )
        self.assertTrue(verdict.eligible)

    def test_an_invented_capability_is_refused_however_confident(self) -> None:
        # The finding says nothing about confidence here; the registry decides.
        finding = Finding(
            finding_id="f1", role="diagnostician", claim="restart it",
            repair=ProposedAction("service.restart_magic"), confidence=Confidence.OBSERVED,
        )
        verdict = eligible_proposal(finding.repair, known=_known, definition_for=_definition)
        self.assertFalse(verdict.eligible)
        self.assertIn("not a capability", verdict.reason)

    def test_a_critical_action_cannot_be_proposed_from_a_finding(self) -> None:
        verdict = eligible_proposal(
            ProposedAction("device.process.stop"), known=_known, definition_for=_definition
        )
        self.assertFalse(verdict.eligible)
        self.assertIn("CRITICAL", verdict.reason)

    def test_no_action_is_not_eligible(self) -> None:
        self.assertFalse(eligible_proposal(None, known=_known).eligible)

    def test_eligibility_grants_nothing(self) -> None:
        out = eligible_proposal(ProposedAction("device.process.list"), known=_known).as_dict()
        for forbidden in ("allow", "grant", "approval", "permission"):
            self.assertNotIn(forbidden, out)


class TestSupportedMeansEvidence(unittest.TestCase):
    def test_a_finding_citing_evidence_is_supported(self) -> None:
        finding = Finding(finding_id="f", role="explorer", claim="port is closed",
                          evidence=("log:12",))
        self.assertTrue(finding.supported)

    def test_a_finding_with_no_evidence_is_an_opinion(self) -> None:
        self.assertFalse(Finding(finding_id="f", role="critic", claim="probably DNS").supported)

    def test_contradicting_evidence_unsupports_a_finding(self) -> None:
        finding = Finding(finding_id="f", role="diagnostician", claim="it crashed",
                          evidence=("log:1",), contradicting=("ps:alive",))
        self.assertFalse(finding.supported)


class TestFindingsCarryReferencesNotContent(unittest.TestCase):
    def test_the_dict_carries_evidence_ids_only(self) -> None:
        finding = Finding(finding_id="f", role="explorer", claim="x", evidence=("exec:1",))
        serialized = str(finding.as_dict())
        self.assertIn("exec:1", serialized)
        # Nothing that looks like file content or a secret rides along.
        self.assertNotIn("BEGIN", serialized)

    def test_a_round_trip_preserves_the_structure(self) -> None:
        finding = Finding(
            finding_id="f1", role="diagnostician", claim="the port is not bound",
            resource="service:api", evidence=("exec:9",), missing=("netstat",),
            diagnostic=ProposedAction("device.process.list"),
            confidence=Confidence.OBSERVED, status=FindingStatus.SUPPORTED,
        )
        restored = Finding.from_dict(finding.as_dict())
        self.assertEqual(restored.claim, finding.claim)
        self.assertEqual(restored.evidence, finding.evidence)
        assert restored.diagnostic is not None
        self.assertEqual(restored.diagnostic.type, "device.process.list")
        self.assertIs(restored.confidence, Confidence.OBSERVED)

    def test_an_unknown_confidence_or_status_does_not_crash_the_load(self) -> None:
        restored = Finding.from_dict({"finding_id": "f", "role": "r", "claim": "c",
                                      "confidence": "0.87", "status": "maybe"})
        self.assertIs(restored.confidence, Confidence.UNKNOWN)
        self.assertIs(restored.status, FindingStatus.PROPOSED)

    def test_a_proposed_action_without_a_type_is_dropped(self) -> None:
        restored = Finding.from_dict({"finding_id": "f", "role": "r", "claim": "c",
                                      "repair": {"parameters": {"x": 1}}})
        self.assertIsNone(restored.repair)


class TestConfidenceIsACategory(unittest.TestCase):
    def test_confidence_has_no_numeric_form(self) -> None:
        # A model's "0.87" is not a measured probability, and the type refuses to
        # offer one.
        self.assertEqual({c.value for c in Confidence},
                         {"observed", "inferred", "contested", "unknown"})


if __name__ == "__main__":
    unittest.main()
