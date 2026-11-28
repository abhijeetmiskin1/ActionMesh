"""CausalXRay E-02/E-03 — a cause is stated only when an observation supports it.

The failure this holds shut: a confident diagnosis from a symptom. "The health check
failed" is compatible with a stopped process, a port conflict and a broken dependency,
and reporting one of them as *the* cause sends someone to fix the wrong thing.
"""

from __future__ import annotations

import unittest

from actionmesh.voiceos.causalxray import (
    MAX_GAPS,
    Confidence,
    Fault,
    Observation,
    Status,
    diagnose,
)


def _healthy_check(bearing: str = "supports", kind: str = "service_health") -> Observation:
    return Observation(kind=kind, bearing=bearing, source=f"exec:{kind}")


class TestNoEvidenceMeansNoConclusion(unittest.TestCase):
    def test_no_observations_yields_unknown_cause(self) -> None:
        incident = diagnose(incident_id="i1", resource="service:api", symptom="it is down")
        self.assertIs(incident.conclusion, Fault.UNKNOWN_CAUSE)
        self.assertEqual(incident.hypotheses, (), "nothing was checked, so nothing is proposed")

    def test_a_symptom_alone_never_produces_a_specific_cause(self) -> None:
        # The words "crashed" and "memory" in a symptom must not become a diagnosis.
        incident = diagnose(
            incident_id="i2", resource="service:api",
            symptom="it crashed, probably a memory leak",
        )
        self.assertIs(incident.conclusion, Fault.UNKNOWN_CAUSE)


class TestADirectObservationConcludes(unittest.TestCase):
    def test_a_failed_health_check_that_names_its_finding_concludes_it(self) -> None:
        incident = diagnose(
            incident_id="i3", resource="service:api", symptom="not answering",
            observations=(Observation("service_health", "supports",
                                      fault=Fault.SERVICE_UNREACHABLE, source="exec:9"),),
        )
        self.assertIs(incident.conclusion, Fault.SERVICE_UNREACHABLE)

    def test_an_absent_process_concludes_only_when_the_check_names_the_fault(self) -> None:
        incident = diagnose(
            incident_id="i4", resource="process:api", symptom="not running",
            observations=(Observation("process_presence", "supports",
                                      fault=Fault.PROCESS_MISSING, source="ps:1"),),
        )
        self.assertIs(incident.conclusion, Fault.PROCESS_MISSING)

    def test_a_refuting_observation_does_not_become_the_conclusion(self) -> None:
        incident = diagnose(
            incident_id="i5", resource="service:api", symptom="fine?",
            observations=(Observation("service_health", "refutes", source="exec:2"),),
        )
        self.assertIs(incident.conclusion, Fault.UNKNOWN_CAUSE)


class TestConflictingEvidenceIsNotResolved(unittest.TestCase):
    def test_support_and_refutation_on_one_check_is_contested(self) -> None:
        incident = diagnose(
            incident_id="i6", resource="service:api", symptom="intermittent",
            observations=(
                Observation("service_health", "supports",
                            fault=Fault.SERVICE_UNREACHABLE, source="exec:1"),
                Observation("service_health", "refutes", source="exec:2"),
            ),
        )
        contested = [h for h in incident.hypotheses if h.confidence is Confidence.CONTESTED]
        self.assertTrue(contested)
        self.assertIs(contested[0].status, Status.UNRESOLVED)
        self.assertIs(incident.conclusion, Fault.UNKNOWN_CAUSE, "a contest decides nothing")


class TestGapsAreNamed(unittest.TestCase):
    def test_a_missing_check_is_proposed_as_a_hypothesis(self) -> None:
        # Health was checked, dependency state was not; the gap is worth naming.
        incident = diagnose(
            incident_id="i7", resource="service:api", symptom="down",
            observations=(Observation("service_health", "supports", fault=Fault.SERVICE_UNREACHABLE, source="exec:1"),),
        )
        gaps = [h for h in incident.hypotheses if h.missing]
        self.assertTrue(gaps, "an unchecked related check is proposed")
        self.assertTrue(all(h.diagnostic for h in gaps))

    def test_gaps_are_bounded(self) -> None:
        incident = diagnose(
            incident_id="i8", resource="service:api", symptom="down",
            observations=(Observation("service_health", "supports", fault=Fault.SERVICE_UNREACHABLE, source="exec:1"),),
        )
        self.assertLessEqual(len([h for h in incident.hypotheses if h.missing]), MAX_GAPS)

    def test_an_unrelated_check_is_not_proposed(self) -> None:
        # A service incident should not suggest checking a file hash.
        incident = diagnose(
            incident_id="i9", resource="service:api", symptom="down",
            observations=(Observation("service_health", "supports", fault=Fault.SERVICE_UNREACHABLE, source="exec:1"),),
        )
        proposed = {h.diagnostic for h in incident.hypotheses if h.missing}
        self.assertNotIn("file_hash", proposed)


class TestRankingIsExplainable(unittest.TestCase):
    def test_more_support_ranks_higher(self) -> None:
        from actionmesh.voiceos.causalxray import Hypothesis

        supported = Hypothesis("a", Fault.SERVICE_UNREACHABLE, "r", "d",
                               supporting=(Observation("service_health", "supports",
                                                       fault=Fault.SERVICE_UNREACHABLE),))
        bare = Hypothesis("b", Fault.SERVICE_UNREACHABLE, "r", "d")
        self.assertGreater(supported.rank, bare.rank)

    def test_hypotheses_come_back_sorted(self) -> None:
        incident = diagnose(
            incident_id="i10", resource="service:api", symptom="down",
            observations=(Observation("service_health", "supports", fault=Fault.SERVICE_UNREACHABLE, source="exec:1"),
                          Observation("dependency_state", "refutes", source="exec:2")),
        )
        ranks = [h.rank for h in incident.hypotheses]
        self.assertEqual(ranks, sorted(ranks, reverse=True))


class TestTheReportCarriesItsEvidence(unittest.TestCase):
    def test_the_incident_names_the_sources_it_read(self) -> None:
        incident = diagnose(
            incident_id="i11", resource="service:api", symptom="down",
            observations=(Observation("service_health", "supports", fault=Fault.SERVICE_UNREACHABLE, source="exec:1"),),
        )
        self.assertIn("exec:1", incident.evidence)
        self.assertIn("hypotheses", incident.as_dict())

    def test_the_report_grants_nothing(self) -> None:
        out = diagnose(
            incident_id="i12", resource="service:api", symptom="down",
            observations=(Observation("service_health", "supports", fault=Fault.SERVICE_UNREACHABLE, source="exec:1"),),
        ).as_dict()
        for forbidden in ("allow", "grant", "approval", "permission"):
            self.assertNotIn(forbidden, out)


if __name__ == "__main__":
    unittest.main()


class TestOneCheckCannotConfirmThreeFaults(unittest.TestCase):
    """Found by running it: one unattributed health check marked three faults direct.

    A failed health check does not say whether the endpoint was unreachable, answered
    unhealthy, or answered wrongly — those are different findings from different
    results. Marking all three as directly supported is the confident-wrong answer
    this module exists to prevent.
    """

    def test_an_unattributed_check_concludes_nothing(self) -> None:
        incident = diagnose(
            incident_id="u1", resource="service:api", symptom="down",
            observations=(Observation("service_health", "supports", source="exec:1"),),
        )
        self.assertIs(incident.conclusion, Fault.UNKNOWN_CAUSE)
        direct = [h for h in incident.hypotheses if h.confidence is Confidence.DIRECT]
        self.assertEqual(direct, [], "no fault is directly established")

    def test_an_unattributed_check_is_consistent_with_the_family_but_unresolved(self) -> None:
        incident = diagnose(
            incident_id="u2", resource="service:api", symptom="down",
            observations=(Observation("service_health", "supports", source="exec:1"),),
        )
        family = [h for h in incident.hypotheses
                  if h.confidence is Confidence.CONSISTENT and not h.missing]
        self.assertTrue(family, "the family it bears on is reported")
        self.assertTrue(all(h.status is Status.UNRESOLVED for h in family))

    def test_an_attributed_check_concludes_exactly_one_fault(self) -> None:
        incident = diagnose(
            incident_id="u3", resource="service:api", symptom="down",
            observations=(Observation("service_health", "supports",
                                      fault=Fault.SERVICE_UNHEALTHY, source="exec:1"),),
        )
        self.assertIs(incident.conclusion, Fault.SERVICE_UNHEALTHY)
        direct = [h for h in incident.hypotheses if h.confidence is Confidence.DIRECT]
        self.assertEqual([h.fault for h in direct], [Fault.SERVICE_UNHEALTHY])
