"""ProofRoute X — the provenance rules that decide whether agreement is real.

The single most important property here is the one stated in the roadmap: two checks
that read the same source must never be reported as independent. Almost every wrong
"two systems agree" comes from exactly that, so most of these tests are about
*refusal* to confirm.
"""

from __future__ import annotations

import unittest

from actionmesh.core.verification.proof import (
    Observation,
    Outcome,
    SourceKind,
    decide,
)


class TestSameSourceIsOneSource(unittest.TestCase):
    def test_the_same_source_read_twice_does_not_reach_two_sources(self) -> None:
        reads = (
            Observation(source="file:/tmp/state.json", value="on"),
            Observation(source="file:/tmp/state.json", value="on"),
        )
        result = decide(reads, expected="on", required_sources=2)
        self.assertIs(result.outcome, Outcome.REQUIRES_USER)
        self.assertEqual(result.sources, ("file:/tmp/state.json",))

    def test_two_distinct_sources_agreeing_verifies(self) -> None:
        reads = (
            Observation(source="file:/tmp/state.json", value="on"),
            Observation(source="probe:http-8471", value="on"),
        )
        result = decide(reads, expected="on", required_sources=2)
        self.assertIs(result.outcome, Outcome.VERIFIED)
        self.assertEqual(result.sources, ("file:/tmp/state.json", "probe:http-8471"))

    def test_a_derived_observation_cannot_corroborate(self) -> None:
        # A value computed from another observation shares its failure mode.
        reads = (
            Observation(source="file:/tmp/state.json", value="on"),
            Observation(source="derived:avg-of-state", value="on", kind=SourceKind.DERIVED),
        )
        result = decide(reads, expected="on", required_sources=2)
        self.assertIs(result.outcome, Outcome.REQUIRES_USER)
        self.assertTrue(any("not independent" in line for line in result.ignored))

    def test_a_providers_own_report_cannot_corroborate_it(self) -> None:
        reads = (
            Observation(source="file:/tmp/state.json", value="on"),
            Observation(source="provider:self", value="on", kind=SourceKind.SAME_PROCESS),
        )
        result = decide(reads, expected="on", required_sources=2)
        self.assertIsNot(result.outcome, Outcome.VERIFIED)


class TestViolatedAndVerified(unittest.TestCase):
    def test_agreement_contradicting_expectation_is_violated(self) -> None:
        reads = (
            Observation(source="a", value="off"),
            Observation(source="b", value="off"),
        )
        result = decide(reads, expected="on", required_sources=2)
        self.assertIs(result.outcome, Outcome.VIOLATED)
        self.assertFalse(result.verified)

    def test_one_source_meeting_a_one_source_requirement_verifies(self) -> None:
        result = decide((Observation(source="a", value="on"),), expected="on")
        self.assertIs(result.outcome, Outcome.VERIFIED)


class TestConflictAndUnknown(unittest.TestCase):
    def test_disagreement_is_conflicting_not_a_majority(self) -> None:
        reads = (
            Observation(source="a", value="on"),
            Observation(source="b", value="on"),
            Observation(source="c", value="off"),
        )
        result = decide(reads, expected="on", required_sources=2)
        self.assertIs(result.outcome, Outcome.CONFLICTING, "2-to-1 is a dispute, not a win")
        self.assertIn("disagree", result.reason)

    def test_no_usable_observation_is_unknown_not_verified(self) -> None:
        result = decide((), expected="on")
        self.assertIs(result.outcome, Outcome.UNKNOWN)

    def test_a_stale_observation_is_excluded_and_named(self) -> None:
        reads = (
            Observation(source="a", value="on", observed_at=0.0, freshness_s=10.0),
            Observation(source="b", value="on", observed_at=95.0, freshness_s=10.0),
        )
        # `now` is 100: source a is 100s old (stale), b is 5s old (fresh).
        result = decide(reads, expected="on", now=100.0, required_sources=2)
        self.assertIs(result.outcome, Outcome.REQUIRES_USER)
        self.assertTrue(any("stale" in line for line in result.ignored))
        self.assertEqual(result.sources, ("b",))

    def test_an_observation_of_the_wrong_subject_is_excluded(self) -> None:
        reads = (
            Observation(source="a", value="on", subject="laptop-1"),
            Observation(source="b", value="off", subject="laptop-2"),
        )
        result = decide(reads, expected="on", subject="laptop-1", required_sources=2)
        # laptop-2's reading cannot count towards a claim about laptop-1; only one
        # usable source remains, so this is a question for a person, not a conflict.
        self.assertIs(result.outcome, Outcome.REQUIRES_USER)
        self.assertTrue(any("laptop-2" in line for line in result.ignored))


class TestAllFiveOutcomesReachable(unittest.TestCase):
    """The roadmap's acceptance: each of the five outcomes must be reachable."""

    def test_every_outcome_is_reachable(self) -> None:
        seen = {
            decide((Observation(source="a", value="on"),), expected="on").outcome,
            decide((Observation(source="a", value="off"),), expected="on").outcome,
            decide(
                (Observation(source="a", value="on"), Observation(source="b", value="off")),
                expected="on", required_sources=1,
            ).outcome,
            decide(
                (Observation(source="a", value="on"),), expected="on", required_sources=2
            ).outcome,
            decide((), expected="on").outcome,
        }
        self.assertEqual(
            seen,
            {Outcome.VERIFIED, Outcome.VIOLATED, Outcome.CONFLICTING,
             Outcome.REQUIRES_USER, Outcome.UNKNOWN},
        )

    def test_a_kind_given_as_a_string_is_accepted_and_an_unknown_one_refused(self) -> None:
        # Found while verifying live: reconstructing from JSON passes "independent",
        # not the enum. Coercing keeps the type usable; an unknown value must be
        # refused rather than falling back to the permissive default.
        obs = Observation(source="a", value="on", kind="independent")  # type: ignore[arg-type]
        self.assertIs(obs.kind, SourceKind.INDEPENDENT)
        with self.assertRaises(ValueError):
            Observation(source="a", kind="whatever")  # type: ignore[arg-type]


if __name__ == "__main__":
    unittest.main()
