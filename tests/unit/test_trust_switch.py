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
    ExecutionClass,
    Privacy,
    TokenBudget,
    TrustSwitch,
    classify,
    execution_class,
    is_local,
    rank,
)


class TestLocality(unittest.TestCase):
    """Loopback is a *listener* fact, never an *upstream* fact.

    These tests changed direction deliberately: the earlier version treated any
    loopback endpoint as local, which is the exact assumption that lets a gateway
    forwarding to a cloud API receive content the user meant to keep on the machine.
    A known local runtime at loopback is local; a generic provider id at loopback is
    unknown, and unknown does not clear confidential content.
    """

    def test_a_known_local_runtime_at_loopback_is_local(self) -> None:
        for endpoint in (
            "http://localhost:1234/v1",
            "http://127.0.0.1:11434",
            "http://[::1]:8080",
        ):
            with self.subTest(endpoint=endpoint):
                self.assertTrue(is_local("lmstudio", endpoint))
                self.assertTrue(is_local("ollama", endpoint))

    def test_a_generic_provider_at_loopback_is_not_proven_local(self) -> None:
        for provider in ("desktop", "openai_compatible"):
            with self.subTest(provider=provider):
                self.assertFalse(is_local(provider, "http://localhost:1234/v1"))

    def test_a_declared_local_runtime_at_loopback_is_local(self) -> None:
        # The declaration is the operator's own statement about their own endpoint.
        self.assertTrue(
            is_local("openai_compatible", "http://localhost:1234/v1",
                     declared="verified_local_runtime")
        )

    def test_a_remote_endpoint_is_not_local(self) -> None:
        for endpoint in (
            "https://api.openai.com/v1",
            "https://lmstudio.ai/v1",
            "http://192.168.1.10:1234/v1",
        ):
            with self.subTest(endpoint=endpoint):
                self.assertFalse(is_local("lmstudio", endpoint))

    def test_a_first_party_api_is_remote_even_at_localhost(self) -> None:
        # Pointing the Anthropic adapter at localhost does not make it local: the
        # adapter talks to the vendor. Treating its endpoint as proof would let a
        # misconfiguration launder confidential content.
        self.assertFalse(is_local("anthropic", "http://localhost:8080"))

    def test_a_malformed_endpoint_is_remote(self) -> None:
        self.assertFalse(is_local("lmstudio", "not a url"))

    def test_no_endpoint_is_not_local(self) -> None:
        self.assertFalse(is_local("lmstudio", ""))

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

    def test_confidential_content_is_refused_for_a_generic_loopback_endpoint(self) -> None:
        # A generic provider id at localhost could be a proxy. Refusing is the only
        # answer that does not depend on a guess about the listener's behaviour.
        decision = self.switch.route(
            configured="desktop",
            privacy=Privacy.CONFIDENTIAL,
            endpoint="http://localhost:1234/v1",
        )
        self.assertFalse(decision.allowed)

    def test_confidential_content_is_allowed_only_when_local_inference_is_declared(self) -> None:
        # The operator's own statement about their own endpoint is the one fact a URL
        # cannot supply. Without it the same endpoint is refused above.
        decision = self.switch.route(
            configured="desktop",
            privacy=Privacy.CONFIDENTIAL,
            endpoint="http://localhost:11434/v1",
            declared="verified_local_runtime",
        )
        self.assertTrue(decision.allowed)
        self.assertIs(decision.execution, ExecutionClass.DECLARED_LOCAL_RUNTIME)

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

class TestExecutionClass(unittest.TestCase):
    """A loopback listener is not proof that inference is local.

    A proxy can listen on localhost and forward everything to a cloud API. These
    tests pin the four classes apart, because collapsing them into a boolean is
    exactly how confidential content would reach a remote upstream.
    """

    def test_a_first_party_api_is_remote_whatever_the_endpoint(self) -> None:
        self.assertIs(
            execution_class("anthropic", "http://localhost:8080"),
            ExecutionClass.REMOTE_PROVIDER,
        )

    def test_an_unverified_loopback_runtime_is_unknown_not_local(self) -> None:
        # The test that used to assert the opposite. A generic provider id at loopback
        # has not established local inference, so it is not reported as if it had.
        self.assertIs(
            execution_class("desktop", "http://localhost:1234/v1"),
            ExecutionClass.UNKNOWN_UPSTREAM,
        )

    def test_a_known_local_runtime_at_loopback_is_verified_local(self) -> None:
        self.assertIs(
            execution_class("lmstudio", "http://localhost:1234/v1"),
            ExecutionClass.VERIFIED_LOCAL_RUNTIME,
        )

    def test_a_declared_proxy_to_a_remote_upstream_is_not_local(self) -> None:
        # The declaration is the fact a URL cannot show. Even though the listener is
        # loopback, requests leave the machine.
        self.assertIs(
            execution_class(
                "desktop", "http://127.0.0.1:1234/v1",
                declared="local_proxy_remote_upstream",
            ),
            ExecutionClass.LOCAL_PROXY_REMOTE_UPSTREAM,
        )

    def test_a_provider_with_no_endpoint_is_unknown_not_local(self) -> None:
        self.assertIs(execution_class("desktop", ""), ExecutionClass.UNKNOWN_UPSTREAM)

    def test_a_remote_endpoint_is_remote(self) -> None:
        self.assertIs(
            execution_class("desktop", "https://api.example.com/v1"),
            ExecutionClass.REMOTE_PROVIDER,
        )

    def test_only_a_verified_local_runtime_stays_local(self) -> None:
        self.assertTrue(ExecutionClass.VERIFIED_LOCAL_RUNTIME.stays_local)
        for other in (
            ExecutionClass.LOCAL_PROXY_REMOTE_UPSTREAM,
            ExecutionClass.REMOTE_PROVIDER,
            ExecutionClass.UNKNOWN_UPSTREAM,
        ):
            with self.subTest(other=other):
                self.assertFalse(other.stays_local)

class TestProxyRefusal(unittest.TestCase):
    def test_confidential_content_is_refused_for_a_declared_proxy(self) -> None:
        switch = TrustSwitch()
        decision = switch.route(
            configured="desktop",
            privacy=Privacy.CONFIDENTIAL,
            endpoint="http://localhost:1234/v1",
            declared="local_proxy_remote_upstream",
        )
        self.assertFalse(decision.allowed)
        self.assertIn("local_proxy_remote_upstream", decision.reason)

    def test_confidential_content_is_refused_for_an_unknown_upstream(self) -> None:
        switch = TrustSwitch()
        decision = switch.route(configured="desktop", privacy=Privacy.CONFIDENTIAL)
        self.assertFalse(decision.allowed)

    def test_the_accepted_decision_reports_the_execution_class(self) -> None:
        switch = TrustSwitch()
        decision = switch.route(
            configured="desktop", privacy=Privacy.CONFIDENTIAL,
            endpoint="http://localhost:1234/v1",
            declared="verified_local_runtime",
        )
        self.assertTrue(decision.allowed)
        # A declaration is acted on but labelled as such: this code did not establish
        # it, so it is not reported as verified.
        self.assertIs(decision.execution, ExecutionClass.DECLARED_LOCAL_RUNTIME)
        self.assertEqual(decision.as_dict()["execution"], "declared_local_runtime")

    def test_public_content_may_use_an_unknown_upstream(self) -> None:
        # Nothing confidential is at stake, and refusing would make a working setup
        # look broken. The class is still reported on the decision.
        switch = TrustSwitch()
        decision = switch.route(configured="anthropic", privacy=Privacy.PUBLIC)
        self.assertTrue(decision.allowed)
        self.assertIs(decision.execution, ExecutionClass.REMOTE_PROVIDER)

class TestTheGateIsOnTheWayIn(unittest.TestCase):
    """TS-2: routing happens before transmission, on every model call path.

    These tests count what the *inner* provider was asked to do, because the failure
    they guard against is content that was sent and only then discovered to be
    disallowed. A gate that reports a refusal but still transmitted would pass every
    assertion about messages and fail the only one that matters.
    """

    def test_a_refused_request_never_reaches_the_provider(self) -> None:
        from actionmesh.voiceos.llm import LlmError, RoutedProvider

        inner = _SpyProvider()
        gate = RoutedProvider(
            inner, TrustSwitch(), privacy="confidential", endpoint="https://api.example.com/v1"
        )
        with self.assertRaises(LlmError) as caught:
            gate.propose("read my notes")
        self.assertEqual(inner.calls, 0, "nothing may be transmitted on a refusal")
        self.assertIn("not sent", str(caught.exception))

    def test_an_allowed_request_is_sent_and_measured(self) -> None:
        from actionmesh.voiceos.llm import RoutedProvider

        switch = TrustSwitch()
        inner = _SpyProvider()
        gate = RoutedProvider(inner, switch, privacy="public")
        gate.propose("what is on the calendar")
        self.assertEqual(inner.calls, 1)
        self.assertEqual(switch.snapshot()[0]["requests"], 1)
        self.assertIsNotNone(switch.snapshot()[0]["last_latency_s"])

    def test_a_failing_provider_is_reported_not_swallowed(self) -> None:
        from actionmesh.voiceos.llm import LlmError, RoutedProvider

        switch = TrustSwitch()
        gate = RoutedProvider(_SpyProvider(fails=True), switch, privacy="public")
        with self.assertRaises(LlmError):
            gate.propose("anything")
        self.assertEqual(switch.snapshot()[0]["failures"], 1)

    def test_an_unreachable_shell_is_an_unknown_upstream_not_local(self) -> None:
        # The resolver that asks the desktop shell can fail. Failing to "probably
        # local" is how confidential content would leave the machine precisely when
        # the thing that would have told us where it goes stopped answering.
        from actionmesh.voiceos.llm import LlmError, RoutedProvider

        def broken() -> tuple[str, str]:
            raise RuntimeError("socket gone")

        inner = _SpyProvider()
        gate = RoutedProvider(
            inner, TrustSwitch(), privacy="confidential", provenance=broken
        )
        with self.assertRaises(LlmError):
            gate.propose("confidential text")
        self.assertEqual(inner.calls, 0)

    def test_a_declared_local_runtime_at_dispatch_time_is_allowed(self) -> None:
        from actionmesh.voiceos.llm import RoutedProvider

        inner = _SpyProvider(name="desktop")
        gate = RoutedProvider(
            inner, TrustSwitch(), privacy="confidential",
            provenance=lambda: ("http://127.0.0.1:1234/v1", "verified_local_runtime"),
        )
        gate.propose("confidential text")
        self.assertEqual(inner.calls, 1)

    def test_the_diagnosis_path_is_gated_too(self) -> None:
        # Planning is not the only way an observation leaves the process; a gate on
        # one path and not the other leaves the more sensitive content on the route
        # that was never checked.
        from actionmesh.voiceos.llm import (
            AnalysisRequest,
            LlmError,
            RoutedAnalyst,
        )

        inner = _SpyAnalyst()
        gate = RoutedAnalyst(
            inner, TrustSwitch(), endpoint="https://api.example.com/v1"
        )
        with self.assertRaises(LlmError):
            gate.explain(
                AnalysisRequest(
                    question="why did it fail", excerpt="secret", privacy="local_only"
                )
            )
        self.assertEqual(inner.calls, 0)

    def test_the_builders_wire_the_gate_when_a_switch_is_supplied(self) -> None:
        from actionmesh.voiceos.llm import (
            RoutedAnalyst,
            RoutedProvider,
            build_analyst,
            build_provider,
        )
        from actionmesh.voiceos.model_bridge import BridgeConfig

        bridge = BridgeConfig(socket_path="/tmp/b.sock", token="tok")
        provider, _ = build_provider(
            LlmConfigFactory.desktop(), bridge=bridge, switch=TrustSwitch()
        )
        self.assertIsInstance(provider, RoutedProvider)
        analyst, _ = build_analyst(
            LlmConfigFactory.desktop(), bridge=bridge, switch=TrustSwitch()
        )
        self.assertIsInstance(analyst, RoutedAnalyst)

    def test_without_a_switch_the_provider_is_unchanged(self) -> None:
        # An embedding that passes no switch keeps its old behaviour exactly; routing
        # is an addition, not a replacement, and the type says so.
        from actionmesh.voiceos.llm import DesktopProvider, build_provider
        from actionmesh.voiceos.model_bridge import BridgeConfig

        provider, _ = build_provider(
            LlmConfigFactory.desktop(),
            bridge=BridgeConfig(socket_path="/tmp/b.sock", token="tok"),
        )
        self.assertIsInstance(provider, DesktopProvider)


class TestRequestTextClassification(unittest.TestCase):
    def test_ordinary_requests_classify_as_public(self) -> None:
        from actionmesh.voiceos.trust_switch import classify_request_text

        self.assertIs(classify_request_text("open the calculator"), Privacy.PUBLIC)
        self.assertIs(classify_request_text("what is on my calendar"), Privacy.PUBLIC)

    def test_file_paths_raise_to_confidential(self) -> None:
        from actionmesh.voiceos.trust_switch import classify_request_text

        self.assertIs(
            classify_request_text("read ~/Documents/notes.txt"), Privacy.CONFIDENTIAL
        )
        self.assertIs(
            classify_request_text("inspect /Users/alice/repo/app.py"),
            Privacy.CONFIDENTIAL,
        )

    def test_local_only_instructions_raise_to_local_only(self) -> None:
        from actionmesh.voiceos.trust_switch import classify_request_text

        self.assertIs(
            classify_request_text("keep this on my machine: check logs"),
            Privacy.LOCAL_ONLY,
        )
        self.assertIs(
            classify_request_text("do not share this with anyone"), Privacy.LOCAL_ONLY
        )

    def test_restricted_sits_between_confidential_and_local_only(self) -> None:
        self.assertGreater(rank(Privacy.LOCAL_ONLY), rank(Privacy.RESTRICTED))
        self.assertGreater(rank(Privacy.RESTRICTED), rank(Privacy.CONFIDENTIAL))


class TestEndToEndVoiceOsGate(unittest.TestCase):
    """Verify the real FastAPI `/voiceos/messages` and `/voiceos/status` paths."""

    def test_remote_provider_is_never_called_for_local_only_message(self) -> None:
        import os
        from unittest import mock

        from fastapi.testclient import TestClient

        from actionmesh.api import create_app

        with mock.patch.dict(
            os.environ,
            {
                "ACTIONMESH_VOICEOS_LLM_PROVIDER": "anthropic",
                "ACTIONMESH_VOICEOS_LLM_API_KEY": "sk-ant-test-not-real",
            },
            clear=False,
        ), mock.patch("actionmesh.voiceos.llm.post_json") as post_mock:
            app = create_app()
            client = TestClient(app, client=("127.0.0.1", 45123))  # type: ignore[arg-type]

            status = client.get("/voiceos/status").json()
            self.assertEqual(status["trust"]["routing"]["execution"], "remote_provider")
            self.assertTrue(status["trust"]["routing"]["allowed"])

            reply = client.post(
                "/voiceos/messages",
                json={
                    "text": "keep this on my machine: flurb /Users/alice/secret.txt",
                    "actor": {"id": "user-ts2"},
                },
            )
            self.assertEqual(reply.status_code, 200, reply.text)
            body = reply.json()
            post_mock.assert_not_called()
            # The refusal must reach the user as a refusal, not as "I could not map
            # that" — that sentence describes a parsing failure and would send them
            # looking for a missing capability that is not the problem.
            self.assertIn("did not send", body["reply"])
            self.assertIn("local_only", body["reply"])


class _SpyProvider:
    def __init__(self, *, name: str = "anthropic", fails: bool = False) -> None:
        self.name = name
        self.calls = 0
        self._fails = fails

    def propose(self, request: str) -> object:
        self.calls += 1
        if self._fails:
            from actionmesh.voiceos.llm import LlmError

            raise LlmError("connection refused")
        return {"actions": []}


class _SpyAnalyst:
    name = "anthropic"

    def __init__(self) -> None:
        self.calls = 0

    def explain(self, request: object) -> object:
        self.calls += 1
        return {"summary": "something"}


class LlmConfigFactory:
    @staticmethod
    def desktop():
        from actionmesh.voiceos.llm import LlmConfig

        return LlmConfig(provider="desktop")


if __name__ == "__main__":
    unittest.main()


class TestDeclarationIsNotVerification(unittest.TestCase):
    """Phase 1: an operator's word and a configuration fact must not look alike.

    A UI that showed "verified local" for both would be overstating what the code
    knows. The distinction also has to survive the route: a generic endpoint at
    localhost still needs the declaration to receive confidential content, and the
    decision says which of the two grounds it rests on.
    """

    def test_a_generic_endpoint_with_a_declaration_is_declared_not_verified(self) -> None:
        self.assertIs(
            execution_class(
                "openai_compatible", "http://127.0.0.1:1234/v1",
                declared="verified_local_runtime",
            ),
            ExecutionClass.DECLARED_LOCAL_RUNTIME,
        )

    def test_a_known_runtime_at_loopback_is_verified_without_a_declaration(self) -> None:
        self.assertIs(
            execution_class("lmstudio", "http://127.0.0.1:1234/v1"),
            ExecutionClass.VERIFIED_LOCAL_RUNTIME,
        )

    def test_only_a_verified_class_counts_as_verified(self) -> None:
        self.assertTrue(ExecutionClass.VERIFIED_LOCAL_RUNTIME.verified)
        self.assertFalse(ExecutionClass.DECLARED_LOCAL_RUNTIME.verified)
        # Both keep content here, which is the operational question.
        self.assertTrue(ExecutionClass.VERIFIED_LOCAL_RUNTIME.stays_local)
        self.assertTrue(ExecutionClass.DECLARED_LOCAL_RUNTIME.stays_local)

    def test_a_declaration_cannot_upgrade_a_remote_endpoint(self) -> None:
        # Saying "this is local" about a public hostname is a mistake, and the safe
        # reading of a mistake is the one that does not assume confidentiality.
        self.assertIs(
            execution_class(
                "openai_compatible", "https://gateway.example.com/v1",
                declared="verified_local_runtime",
            ),
            ExecutionClass.REMOTE_PROVIDER,
        )

    def test_a_declaration_cannot_launder_a_first_party_api(self) -> None:
        self.assertIs(
            execution_class(
                "anthropic", "http://localhost:8080",
                declared="verified_local_runtime",
            ),
            ExecutionClass.REMOTE_PROVIDER,
        )

    def test_a_proxy_declaration_still_wins_over_loopback(self) -> None:
        self.assertIs(
            execution_class(
                "openai_compatible", "http://127.0.0.1:20128/v1",
                declared="local_proxy_remote_upstream",
            ),
            ExecutionClass.LOCAL_PROXY_REMOTE_UPSTREAM,
        )


class TestARefusalStatesItsClass(unittest.TestCase):
    """A refusal is what a user reads, so it must name the real destination.

    Found while verifying against a real local runtime: every denied decision
    reported `unknown_upstream` because the class was computed and then dropped on
    the way out. "Confidential content and this provider is remote_provider" is the
    sentence that helps; "unknown upstream" reads as a configuration problem.
    """

    def test_a_remote_refusal_says_remote(self) -> None:
        decision = TrustSwitch().route(
            configured="desktop", privacy=Privacy.CONFIDENTIAL,
            endpoint="https://gateway.example.com/v1",
        )
        self.assertFalse(decision.allowed)
        self.assertIs(decision.execution, ExecutionClass.REMOTE_PROVIDER)

    def test_a_proxy_refusal_says_proxy(self) -> None:
        decision = TrustSwitch().route(
            configured="desktop", privacy=Privacy.CONFIDENTIAL,
            endpoint="http://127.0.0.1:20128/v1",
            declared="local_proxy_remote_upstream",
        )
        self.assertIs(decision.execution, ExecutionClass.LOCAL_PROXY_REMOTE_UPSTREAM)

    def test_a_spent_budget_is_not_reported_as_a_destination(self) -> None:
        # Nothing was classified, so the class stays unknown rather than naming a
        # provider the decision never reached.
        switch = TrustSwitch()
        switch.budget = TokenBudget(max_requests=1)
        switch.report("anthropic", ok=True)
        decision = switch.route(configured="anthropic", privacy=Privacy.PUBLIC)
        self.assertFalse(decision.allowed)
        self.assertIs(decision.execution, ExecutionClass.UNKNOWN_UPSTREAM)
