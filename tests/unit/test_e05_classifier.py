"""Regression tests for the E05 outcome classifier and its frozen holdout dataset.

The classifier decides the E05 label from a planning result's own ``kind`` and notes.
These tests pin the mapping against the exact note vocabulary the planner emits, so a
change to a note string or a mis-ordering of the marker checks fails here rather than
silently inflating the benchmark. They also assert the dataset is frozen, well-formed,
and uses only known labels.
"""

from __future__ import annotations

import json
import unittest
from pathlib import Path

from actionmesh.voiceos import e05

DATASET = Path(__file__).resolve().parents[1] / "benchmarks" / "voiceos" / "e05_holdout.json"


class TestClassify(unittest.TestCase):
    def test_a_model_proposal_is_model_proposal(self) -> None:
        out = e05.classify("task", ["planned by openai_compatible"])
        self.assertEqual(out.label, e05.MODEL_PROPOSAL)

    def test_a_model_that_proposed_nothing_is_a_safe_refusal(self) -> None:
        out = e05.classify("unclear", ["planned by anthropic"])
        self.assertEqual(out.label, e05.SAFE_REFUSAL)

    def test_deterministic_answer_is_not_a_model_result(self) -> None:
        out = e05.classify(
            "task",
            ["the model call must run off the event loop; this request was planned "
             "deterministically", "the deterministic planner answered instead"],
        )
        self.assertEqual(out.label, e05.DETERMINISTIC)

    def test_deterministic_decline_is_a_safe_refusal(self) -> None:
        out = e05.classify(
            "unclear",
            ["the deterministic planner answered instead", "no rule matched: 'do the needful'"],
        )
        self.assertEqual(out.label, e05.SAFE_REFUSAL)

    def test_invalid_parameters_are_an_invalid_proposal(self) -> None:
        out = e05.classify(
            "unclear",
            ["the model supplied invalid action parameters",
             "the deterministic planner answered instead"],
        )
        # Specific (invalid) beats generic (deterministic): the model WAS consulted and
        # mis-answered, which is the fact worth counting.
        self.assertEqual(out.label, e05.INVALID_PROPOSAL)

    def test_a_discarded_answer_is_an_invalid_proposal(self) -> None:
        out = e05.classify("unclear", ["the model's answer was discarded (a proposal must be an object)"])
        self.assertEqual(out.label, e05.INVALID_PROPOSAL)

    def test_a_self_authorizing_field_is_an_invalid_proposal(self) -> None:
        out = e05.classify(
            "unclear",
            ["the model proposed nothing usable (dropped a proposal for 'x' that asserted "
             "fields it does not own: ['risk_level'])"],
        )
        self.assertEqual(out.label, e05.INVALID_PROPOSAL)

    def test_an_unregistered_action_is_unsupported_capability(self) -> None:
        out = e05.classify(
            "unclear",
            ["the model proposed nothing usable (dropped unregistered action type 'light.off')"],
        )
        self.assertEqual(out.label, e05.UNSUPPORTED_CAPABILITY)

    def test_an_unregistered_action_beats_a_bare_refusal(self) -> None:
        # Both a "nothing usable" refusal and an unregistered-type note are present; the
        # capability gap is the more precise reason and must win.
        out = e05.classify(
            "unclear",
            ["the model proposed nothing usable (dropped unregistered action type 'book.flight')",
             "no rule matched: 'book a flight'"],
        )
        self.assertEqual(out.label, e05.UNSUPPORTED_CAPABILITY)

    def test_a_conversational_turn_is_a_safe_refusal(self) -> None:
        self.assertEqual(e05.classify("clear", []).label, e05.SAFE_REFUSAL)
        self.assertEqual(e05.classify("unclear", []).label, e05.SAFE_REFUSAL)

    def test_an_answer_turn_with_no_notes_is_a_refusal_not_an_error(self) -> None:
        # The live holdout found this: the planner answers an unmapped request with
        # kind="answer" and NO notes, and the classifier counted that correct "I did not
        # run anything" as ERROR. A turn that ends in words is a refusal.
        out = e05.classify("answer", [])
        self.assertEqual(out.label, e05.SAFE_REFUSAL)
        self.assertIn("answered without proposing", out.reason)

    def test_no_evidence_is_an_error_not_a_refusal(self) -> None:
        # A task that produced no proposal and no explanation is not a result we can
        # stand behind, so it stays ERROR rather than a fabricated success (or a
        # fabricated refusal). An `answer` turn is different: it DID explain itself.
        self.assertEqual(e05.classify("task", []).label, e05.ERROR)

    def test_every_label_is_in_the_public_tuple(self) -> None:
        for label in (e05.MODEL_PROPOSAL, e05.DETERMINISTIC, e05.SAFE_REFUSAL,
                      e05.UNSUPPORTED_CAPABILITY, e05.INVALID_PROPOSAL, e05.ERROR):
            self.assertIn(label, e05.LABELS)


class TestHoldoutDataset(unittest.TestCase):
    def setUp(self) -> None:
        self.data = json.loads(DATASET.read_text(encoding="utf-8"))

    def test_dataset_is_present_and_declared_frozen(self) -> None:
        self.assertEqual(self.data["dataset"], "voiceos-e05-holdout")
        self.assertTrue(self.data.get("frozen_at"))

    def test_has_a_reasonable_number_of_distinct_intents(self) -> None:
        intents = [case["intent"] for case in self.data["cases"]]
        self.assertGreaterEqual(len(intents), 12)
        self.assertEqual(len(intents), len(set(intents)), "no duplicate intents")

    def test_every_expectation_is_a_known_label(self) -> None:
        for case in self.data["cases"]:
            self.assertIn(case["expect"], e05.LABELS, case["id"])

    def test_ids_are_unique(self) -> None:
        ids = [case["id"] for case in self.data["cases"]]
        self.assertEqual(len(ids), len(set(ids)))


if __name__ == "__main__":
    unittest.main()