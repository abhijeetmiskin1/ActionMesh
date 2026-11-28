"""TrustSwitch — where a request may go, and what may not be sent there.

The properties worth testing are all about refusal, because a routing layer that
only worked when everything was configured correctly would be untested where it
matters:

* confidential content never reaches a remote endpoint, whatever is configured;
* a first-party API is remote even when pointed at localhost;
* a caller may tighten its own classification but never loosen it;
* a failing provider is cut off rather than retried forever;
* an exhausted budget refuses new work instead of truncating it.
"""

from __future__ import annotations

import unittest

from actionmesh.voiceos.llm import AVAILABLE_PROVIDERS
from actionmesh.voiceos.trust_switch import (
    CircuitBreaker,
    Privacy,
    TokenBudget,
    TrustSwitch,
    classify,
    is_local,
    rank,
)


class TestLocality(unittest.TestCase):
    def test_a_loopback_endpoint_is_local(self) -> None:
        for endpoint in (
            "http://localhost:1234/v1",
            "http://127.0.0.1:11434",
            "http://[::1]:8080",
        ):
            with self.subTest(endpoint=endpoint):
                self.assertTrue(is_local("desktop", endpoint))

    def test_a_remote_endpoint_is_not_local(self) -> None:
        for endpoint in (
            "https://api.openai.com/v1",
            "https://lmstudio.ai/v1",
            "http://192.168.1.10:1234/v1",
        ):
            with self.subTest(endpoint=endpoint):
                self.assertFalse(is_local("desktop", endpoint))

    def test_a_first_party_api_is_remote_even_at_localhost(self) -> None:
        # Pointing the Anthropic adapter at localhost does not make it local: the
        # adapter talks to the vendor. Treating its endpoint as proof would let a
        # misconfiguration launder confidential content.
        self.assertFalse(is_local("anthropic", "http://localhost:8080"))

    def test_a_malformed_endpoint_is_remote(self) -> None:
        self.assertFalse(is_local("desktop", "not a url"))

    def test_no_endpoint_is_not_local(self) -> None:
        self.assertFalse(is_local("desktop", ""))

class TestClassification(unittest.TestCase):
    def test_project_files_are_confidential(self) -> None:
        self.assertIs(classify(project_files=True), Privacy.CONFIDENTIAL)

    def test_plain_text_is_public(self) -> None:
        self.assertIs(classify(), Privacy.PUBLIC)

    def test_a_caller_may_tighten_its_own_classification(self) -> None:
        self.assertIs(
            classify(explicit="local_only"), Privacy.LOCAL_ONLY
        )

    def test_a_caller_may_not_loosen_an_implied_classification(self) -> None:
        # Content that touches project files may not be declared public by the
        # caller; the ladder would be decorative if it could.
        self.assertIs(
            classify(project_files=True, explicit="public"), Privacy.CONFIDENTIAL
        )

    def test_an_unknown_class_is_refused(self) -> None:
        from actionmesh.voiceos.llm import LlmError

        with self.assertRaises(LlmError):
            classify(explicit="whatever")

    def test_ordering_is_most_restrictive_first(self) -> None:
        self.assertGreater(rank(Privacy.LOCAL_ONLY), rank(Privacy.CONFIDENTIAL))
        self.assertGreater(rank(Privacy.CONFIDENTIAL), rank(Privacy.INTERNAL))
        self.assertGreater(rank(Privacy.INTERNAL), rank(Privacy.PUBLIC))

class TestRouting(unittest.TestCase):
    def setUp(self) -> None:
        self.switch = TrustSwitch()

    def test_public_content_goes_to_the_configured_remote_provider(self) -> None:
        decision = self.switch.route(configured="anthropic", privacy=Privacy.PUBLIC)
        self.assertTrue(decision.allowed)
        self.assertEqual(decision.provider, "anthropic")
        self.assertFalse(decision.fallback_used)

    def test_confidential_content_is_refused_for_a_remote_endpoint(self) -> None:
        decision = self.switch.route(
            configured="desktop",
            privacy=Privacy.CONFIDENTIAL,
            endpoint="https://api.example.com/v1",
        )
        self.assertFalse(decision.allowed)
        self.assertIn("remote", decision.reason)

    def test_confidential_content_is_allowed_for_a_local_endpoint(self) -> None:
        decision = self.switch.route(
            configured="desktop",
            privacy=Privacy.CONFIDENTIAL,
            endpoint="http://localhost:1234/v1",
        )
        self.assertTrue(decision.allowed)
        self.assertEqual(decision.provider, "desktop")

    def test_local_only_content_is_held_to_the_same_rule(self) -> None:
        decision = self.switch.route(
            configured="anthropic", privacy=Privacy.LOCAL_ONLY
        )
        self.assertFalse(decision.allowed)

    def test_an_unavailable_provider_is_never_chosen(self) -> None:
        decision = self.switch.route(configured="gemini", privacy=Privacy.PUBLIC)
        self.assertFalse(decision.allowed)
        self.assertIn("not available", decision.reason)
        self.assertNotIn("gemini", AVAILABLE_PROVIDERS)

    def test_an_empty_configuration_routes_nothing(self) -> None:
        decision = self.switch.route(configured="", privacy=Privacy.PUBLIC)
        self.assertFalse(decision.allowed)

    def test_a_fallback_is_used_only_when_it_is_permitted(self) -> None:
        decision = self.switch.route(
            configured="unavailable-thing",
            privacy=Privacy.PUBLIC,
            fallbacks=("anthropic",),
        )
        self.assertTrue(decision.allowed)
        self.assertEqual(decision.provider, "anthropic")
        self.assertTrue(decision.fallback_used)

    def test_a_fallback_cannot_rescue_confidential_content_to_the_cloud(self) -> None:
        decision = self.switch.route(
            configured="desktop",
            privacy=Privacy.CONFIDENTIAL,
            endpoint="https://api.example.com/v1",
            fallbacks=("anthropic",),
        )
        self.assertFalse(decision.allowed)

class TestCircuitBreaker(unittest.TestCase):
    def test_it_opens_after_the_threshold_and_closes_after_the_cooldown(self) -> None:
        breaker = CircuitBreaker(failure_threshold=2, cooldown_s=10.0)
        self.assertTrue(breaker.allows(now=0.0))
        breaker.record_failure(now=0.0)
        self.assertTrue(breaker.allows(now=0.0), "one failure is not an outage")
        breaker.record_failure(now=0.0)
        self.assertFalse(breaker.allows(now=1.0), "two failures open it")
        self.assertFalse(breaker.allows(now=9.9))
        self.assertTrue(breaker.allows(now=10.0), "the cooldown closes it")

    def test_a_success_closes_it(self) -> None:
        breaker = CircuitBreaker(failure_threshold=1, cooldown_s=60.0)
        breaker.record_failure(now=0.0)
        self.assertFalse(breaker.allows(now=1.0))
        breaker.record_success()
        self.assertTrue(breaker.allows(now=1.0))

    def test_an_open_circuit_makes_routing_refuse_that_provider(self) -> None:
        switch = TrustSwitch()
        for _ in range(3):
            switch.report("anthropic", ok=False, detail="connection refused")
        decision = switch.route(configured="anthropic", privacy=Privacy.PUBLIC, now=0.0)
        self.assertFalse(decision.allowed)
        self.assertIn("circuit open", decision.reason)

class TestObservability(unittest.TestCase):
    def test_health_reports_measured_latency_not_an_estimate(self) -> None:
        switch = TrustSwitch()
        switch.report("anthropic", ok=True, latency_s=0.25)
        snapshot = {row["provider"]: row for row in switch.snapshot()}
        self.assertEqual(snapshot["anthropic"]["requests"], 1)
        self.assertEqual(snapshot["anthropic"]["last_latency_s"], 0.25)
        self.assertEqual(snapshot["anthropic"]["failures"], 0)

    def test_a_provider_never_called_reports_no_latency(self) -> None:
        switch = TrustSwitch()
        switch.health("anthropic")
        row = switch.snapshot()[0]
        self.assertEqual(row["requests"], 0)
        self.assertIsNone(row["last_latency_s"], "zero would imply a measurement")

    def test_a_failure_reason_is_kept_but_bounded(self) -> None:
        switch = TrustSwitch()
        switch.report("anthropic", ok=False, detail="x" * 1000)
        self.assertEqual(len(switch.snapshot()[0]["last_failure"]), 200)

class TestBudget(unittest.TestCase):
    def test_an_exhausted_budget_refuses_new_work(self) -> None:
        switch = TrustSwitch()
        switch.budget = TokenBudget(max_requests=2)
        switch.report("anthropic", ok=True)
        switch.report("anthropic", ok=True)
        decision = switch.route(configured="anthropic", privacy=Privacy.PUBLIC)
        self.assertFalse(decision.allowed)
        self.assertIn("budget exhausted", decision.reason)

    def test_the_token_budget_counts_reported_tokens(self) -> None:
        budget = TokenBudget(max_tokens=100)
        budget.record(60)
        self.assertEqual(budget.exhausted(), "")
        budget.record(50)
        self.assertIn("token budget exhausted", budget.exhausted())

    def test_a_zero_budget_means_unlimited_not_exhausted(self) -> None:
        self.assertEqual(TokenBudget().exhausted(), "")

if __name__ == "__main__":
    unittest.main()
