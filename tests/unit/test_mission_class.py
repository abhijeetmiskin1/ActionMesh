"""Mission classification — simple requests must stay simple.

The failure that matters most here is over-classification: a request for a panel when
one action would do, burning budget to reach the same answer more slowly. Each test
below names the ordinary request it protects.
"""

from __future__ import annotations

import unittest

from actionmesh.voiceos.mission_class import classify_mission


class TestSimpleStaysSimple(unittest.TestCase):
    def test_common_one_step_requests_are_simple(self) -> None:
        for request in (
            "open Calculator",
            "launch the calculator",
            "open TextEdit",
            "check what is running",
            "what is running",
            "list processes",
            "is the calculator running",
        ):
            with self.subTest(request=request):
                self.assertTrue(
                    classify_mission(request).simple,
                    f"{request!r} is one capability and must not fan out",
                )

    def test_opening_a_named_app_is_simple_even_with_a_polite_prefix(self) -> None:
        self.assertTrue(classify_mission("please open the calculator").simple)

    def test_an_empty_request_is_simple(self) -> None:
        self.assertTrue(classify_mission("").simple)

    def test_a_two_step_open_is_still_simple(self) -> None:
        # "open X and check it" is two mechanical steps, not an investigation.
        self.assertTrue(classify_mission("open Calculator", steps=2).simple)


class TestRealQuestionsActivate(unittest.TestCase):
    def test_a_diagnostic_question_selects_diagnosis(self) -> None:
        result = classify_mission("why did the build fail")
        self.assertFalse(result.simple)
        self.assertIn("diagnosis", result.situations)

    def test_a_named_failure_selects_diagnosis(self) -> None:
        for request in ("the service is not responding", "it crashed again", "backend is down"):
            with self.subTest(request=request):
                self.assertIn("diagnosis", classify_mission(request).situations)

    def test_a_comparison_selects_arbitration(self) -> None:
        self.assertIn(
            "arbitration", classify_mission("compare the two candidate approaches").situations
        )

    def test_a_review_selects_discovery_and_verification(self) -> None:
        situations = classify_mission("review the project configuration").situations
        self.assertIn("discovery", situations)
        self.assertIn("verification", situations)

    def test_an_explicit_verify_selects_verification(self) -> None:
        self.assertIn("verification", classify_mission("double-check that it worked").situations)

    def test_a_flagged_risk_selects_risk(self) -> None:
        self.assertIn("risk", classify_mission("delete the file before you do anything else").situations)


class TestItDoesNotOverreach(unittest.TestCase):
    def test_real_phrases_that_merely_contain_check_stay_simple(self) -> None:
        # "check what is running" is a lookup even though "check" appears in many
        # diagnostic sentences. The simple short-circuit runs first.
        self.assertTrue(classify_mission("check what is running").simple)

    def test_situations_are_capped(self) -> None:
        result = classify_mission(
            "why did it crash, compare the options, review the audit, "
            "double-check, and be careful it is risky"
        )
        self.assertLessEqual(len(result.situations), 3)

    def test_the_reason_names_what_fired(self) -> None:
        result = classify_mission("why did the service crash")
        self.assertIn("why", result.reason.lower())

    def test_a_simple_classification_states_why(self) -> None:
        self.assertIn("one capability", classify_mission("open Calculator").reason)
        self.assertIn("no signal", classify_mission("what is running").reason)


class TestTheDictCarriesNoAuthority(unittest.TestCase):
    def test_it_grants_nothing(self) -> None:
        out = classify_mission("why did it crash").as_dict()
        for forbidden in ("allow", "grant", "approval", "permission"):
            self.assertNotIn(forbidden, out)


if __name__ == "__main__":
    unittest.main()
