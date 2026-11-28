"""AgentArena — arbitration over proposals, and the properties that keep it honest.

The point of a multi-agent layer is not more agents; it is a better answer when they
disagree. These tests pin the ways that goes wrong: agreement counted twice because
two roles read the same file, an unsupported claim promoted to a decision, and a
conflict averaged away instead of surfaced.
"""

from __future__ import annotations

import unittest

from actionmesh.voiceos.arena import (
    Claim,
    Proposal,
    Role,
    Verdict,
    arbitrate,
)


def _proposal(role: Role, *claims: Claim, notes: tuple[str, ...] = ()) -> Proposal:
    return Proposal(role=role, claims=claims, notes=notes)


class TestAgreementCountsDistinctEvidence(unittest.TestCase):
    def test_two_roles_citing_the_same_source_are_one_finding(self) -> None:
        a = Claim(Role.DIAGNOSTICIAN, "the port is closed", ("log:12",))
        b = Claim(Role.SYNTHESIZER, "the port is closed", ("log:12",))
        verdicts = arbitrate((_proposal(Role.DIAGNOSTICIAN, a), _proposal(Role.SYNTHESIZER, b)))
        self.assertEqual(len(verdicts), 1)
        self.assertIs(verdicts[0].verdict, Verdict.AGREED)
        self.assertEqual(verdicts[0].evidence, ("log:12",), "one source, not two")

    def test_different_sources_agreeing_is_reported_as_a_conflict_not_a_vote(self) -> None:
        # Same words, different evidence: the arena must not present this as two
        # independent confirmations, because they are two separate findings.
        a = Claim(Role.DIAGNOSTICIAN, "the port is closed", ("log:12",))
        b = Claim(Role.EXPLORER, "the port is closed", ("scan:3",))
        verdicts = arbitrate((_proposal(Role.DIAGNOSTICIAN, a), _proposal(Role.EXPLORER, b)))
        self.assertIs(verdicts[0].verdict, Verdict.CONFLICTING)
        self.assertEqual(set(verdicts[0].evidence), {"log:12", "scan:3"})

    def test_a_single_supported_claim_is_agreed(self) -> None:
        claim = Claim(Role.VERIFIER, "the file exists", ("path:/tmp/x",))
        verdicts = arbitrate((_proposal(Role.VERIFIER, claim),))
        self.assertIs(verdicts[0].verdict, Verdict.AGREED)
        self.assertEqual(verdicts[0].winners, ("verifier",))


class TestUnsupportedClaimsNeverDecide(unittest.TestCase):
    def test_agreement_without_evidence_is_unsupported(self) -> None:
        a = Claim(Role.CRITIC, "the config is wrong")
        b = Claim(Role.SECURITY, "the config is wrong")
        verdicts = arbitrate((_proposal(Role.CRITIC, a), _proposal(Role.SECURITY, b)))
        self.assertIs(verdicts[0].verdict, Verdict.UNSUPPORTED)
        self.assertEqual(verdicts[0].winners, (), "agreement alone grants nothing")

    def test_an_unsupported_claim_does_not_outrank_a_supported_one(self) -> None:
        # A hundred roles repeating an opinion do not beat one role citing a source.
        unsupported = tuple(
            _proposal(Role.CRITIC, Claim(Role.CRITIC, "the port is closed"))
            for _ in range(5)
        )
        supported = _proposal(
            Role.DIAGNOSTICIAN,
            Claim(Role.DIAGNOSTICIAN, "the port is closed", ("log:12",)),
        )
        verdicts = arbitrate((*unsupported, supported))
        self.assertIs(verdicts[0].verdict, Verdict.AGREED)
        self.assertEqual(verdicts[0].winners, ("diagnostician",))


class TestConflictsAreSurfaced(unittest.TestCase):
    def test_two_different_findings_are_not_merged(self) -> None:
        # Different statements are different contentions; the arena does not pick one.
        a = Claim(Role.DIAGNOSTICIAN, "the port is closed", ("log:12",))
        b = Claim(Role.EXPLORER, "the disk is full", ("df:1",))
        verdicts = arbitrate((_proposal(Role.DIAGNOSTICIAN, a), _proposal(Role.EXPLORER, b)))
        self.assertEqual(len(verdicts), 2, "both findings survive to the reader")

    def test_case_and_punctuation_do_not_create_a_false_conflict(self) -> None:
        a = Claim(Role.DIAGNOSTICIAN, "The port is closed.", ("log:12",))
        b = Claim(Role.VERIFIER, "the port is closed", ("log:12",))
        verdicts = arbitrate((_proposal(Role.DIAGNOSTICIAN, a), _proposal(Role.VERIFIER, b)))
        self.assertEqual(len(verdicts), 1)
        self.assertIs(verdicts[0].verdict, Verdict.AGREED)

    def test_notes_are_preserved(self) -> None:
        # What a role could not establish is the part a naive merge drops and a reader
        # most needs, so it travels with the proposal.
        proposal = _proposal(
            Role.EXPLORER,
            Claim(Role.EXPLORER, "the port is closed", ("scan:3",)),
            notes=("could not read the process table",),
        )
        self.assertEqual(proposal.as_dict()["notes"], ["could not read the process table"])


class TestNothingGrants(unittest.TestCase):
    def test_a_resolution_carries_no_authorisation_field(self) -> None:
        # Structural guarantee: whatever the arena concludes, it cannot be read as a
        # permission. The pipeline downstream is the only thing that authorises.
        claim = Claim(Role.VERIFIER, "the file exists", ("path:/tmp/x",))
        out = arbitrate((_proposal(Role.VERIFIER, claim),))[0].as_dict()
        for forbidden in ("allow", "grant", "approval", "permission", "risk"):
            self.assertNotIn(forbidden, out)


if __name__ == "__main__":
    unittest.main()


class TestArbitrationThroughTheRealRoute(unittest.TestCase):
    """AA-1/AA-3: the route a client actually calls, with its real validation.

    The route is the trust boundary: its body is untrusted, so what matters here is
    that it bounds the input, refuses an unknown role rather than accepting it, and
    never returns anything a client could read as authorisation.
    """

    def setUp(self) -> None:
        from fastapi.testclient import TestClient

        from actionmesh.api import create_app

        self.app = create_app()
        self.client = TestClient(self.app, client=("127.0.0.1", 45123))  # type: ignore[arg-type]

    def post(self, body: dict) -> dict:
        response = self.client.post("/voiceos/arbitrate", json=body)
        self.assertEqual(response.status_code, 200, response.text)
        return response.json()

    def test_a_real_disagreement_is_reported_with_both_sides(self) -> None:
        # The "conflicting proposals" mission: two roles read different sources and
        # reach different conclusions. The arena must surface that, not merge it.
        body = self.post({
            "proposals": [
                {"role": "diagnostician",
                 "claims": [{"statement": "the service is down", "evidence": ["log:12"]}]},
                {"role": "explorer",
                 "claims": [{"statement": "the service is down", "evidence": ["scan:3"]}]},
            ],
        })
        self.assertEqual(body["conflicts"], 1)
        self.assertIs(body["authorizes"], False, "arbitration never authorises")
        resolution = body["resolutions"][0]
        self.assertEqual(resolution["verdict"], "conflicting")
        self.assertEqual(set(resolution["evidence"]), {"log:12", "scan:3"})

    def test_agreement_on_one_source_is_not_double_counted(self) -> None:
        body = self.post({
            "proposals": [
                {"role": "diagnostician",
                 "claims": [{"statement": "the port is closed", "evidence": ["log:12"]}]},
                {"role": "verifier",
                 "claims": [{"statement": "the port is closed", "evidence": ["log:12"]}]},
            ],
        })
        self.assertEqual(body["conflicts"], 0)
        self.assertEqual(body["resolutions"][0]["verdict"], "agreed")
        self.assertEqual(body["resolutions"][0]["evidence"], ["log:12"])

    def test_a_guessing_role_is_marked_unsupported(self) -> None:
        body = self.post({"proposals": [
            {"role": "critic", "claims": [{"statement": "it is probably DNS"}]},
        ]})
        self.assertEqual(body["resolutions"][0]["verdict"], "unsupported")

    def test_an_unknown_role_is_refused(self) -> None:
        response = self.client.post("/voiceos/arbitrate", json={
            "proposals": [{"role": "admin", "claims": [{"statement": "x"}]}],
        })
        self.assertEqual(response.status_code, 400)

    def test_the_body_is_bounded(self) -> None:
        too_many = {"proposals": [
            {"role": "critic", "claims": [{"statement": "x"}]} for _ in range(20)
        ]}
        self.assertEqual(self.client.post("/voiceos/arbitrate", json=too_many).status_code, 400)
        self.assertEqual(self.client.post("/voiceos/arbitrate", json={"proposals": []}).status_code, 400)

    def test_a_role_that_asserted_without_evidence_is_not_silently_dropped(self) -> None:
        # Found live: a critic asserting the same statement with no evidence vanished
        # from the resolution, so a reader would believe only the citing roles spoke.
        body = self.post({
            "proposals": [
                {"role": "diagnostician",
                 "claims": [{"statement": "x is broken", "evidence": ["log:1"]}]},
                {"role": "explorer",
                 "claims": [{"statement": "x is broken", "evidence": ["scan:2"]}]},
                {"role": "critic", "claims": [{"statement": "x is broken"}]},
            ],
        })
        resolution = body["resolutions"][0]
        self.assertIn("critic", resolution["dissenters"], "an unsupported voice is visible")
        self.assertIn("without evidence", resolution["reason"])
