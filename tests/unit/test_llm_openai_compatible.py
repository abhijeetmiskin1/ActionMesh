"""G06 — the direct OpenAI-compatible transport: opt-in endpoint, honest failures.

These tests pin the properties that make the new transport safe to add:

* the destination is the operator's explicit opt-in and nothing else — unset means no
  dial, and a loopback URL may be plaintext while any other host must be https:443;
* the credential, when the server needs one, is read from the environment, carried in
  a Bearer header, and never placed in a payload, a reason, or an error message;
* a tool call is the *only* accepted answer, its arguments must be a JSON object, and
  every malformed shape is an :class:`LlmError` rather than a silently empty proposal;
* an unavailable server, a timeout, and a model that ignores the tool all surface as
  distinct failures, and the planner still falls back to the deterministic plan.

The HTTP layer is mocked through the ``poster`` seam — the same seam the live
acceptance script uses to drive a real loopback server. Nothing here dials.
"""

from __future__ import annotations

import json
import unittest
from typing import Any

from actionmesh.core.planner import RuleBasedPlanner
from actionmesh.voiceos.llm import (
    CHAT_COMPLETIONS_PATH,
    ENV_OPENAI_COMPATIBLE_API_KEY,
    ENV_OPENAI_COMPATIBLE_BASE_URL,
    AnalysisRequest,
    AnthropicAnalyst,
    LlmConfig,
    LlmError,
    LlmPlanner,
    OpenAICompatibleAnalyst,
    OpenAICompatibleProvider,
    build_analyst,
    build_provider,
    openai_compatible_base_url,
    openai_compatible_endpoint,
    openai_compatible_key_from_env,
)
from actionmesh.voiceos.transport import TransportError

LOOPBACK = "http://127.0.0.1:1234/v1"
REMOTE = "https://gateway.example.com/v1"
CATALOG = (("device.app.launch_native", "launch a macOS app by name"),)


_OMIT = object()


def _tool_answer(arguments: Any, *, tool: str = "propose_plan",
                 usage: Any = _OMIT) -> dict[str, Any]:
    """A chat-completions response carrying one forced tool call.

    ``usage`` defaults to a small token block; pass ``usage=None`` to omit the ``usage``
    key entirely (the "server reported nothing" case).
    """
    if usage is _OMIT:
        usage = {"total_tokens": 123}
    text = arguments if isinstance(arguments, str) else json.dumps(arguments)
    body: dict[str, Any] = {
        "choices": [
            {
                "message": {
                    "role": "assistant",
                    "content": "",
                    "tool_calls": [
                        {"type": "function",
                         "function": {"name": tool, "arguments": text}}
                    ],
                },
                "finish_reason": "tool_calls",
            }
        ]
    }
    if usage is not None:
        body["usage"] = usage
    return body


def _provider(**kwargs: Any) -> OpenAICompatibleProvider:
    options: dict[str, Any] = {
        "name": "openai_compatible",
        "model": "mist-8b",
        "base_url": LOOPBACK,
        "catalog": lambda: CATALOG,
    }
    options.update(kwargs)
    return OpenAICompatibleProvider(**options)


class TestEndpointOptIn(unittest.TestCase):
    def test_a_loopback_url_may_be_plaintext_on_any_port(self) -> None:
        for base in (
            "http://127.0.0.1:1234/v1",
            "http://localhost:11434/v1",
            "http://[::1]:8080/v1",
        ):
            with self.subTest(base=base):
                endpoint = openai_compatible_endpoint(base)
                self.assertTrue(endpoint.endswith("/" + CHAT_COMPLETIONS_PATH))
                self.assertIn("127.0.0.1" if "127.0.0.1" in base else "", endpoint)
        self.assertEqual(
            openai_compatible_endpoint("http://127.0.0.1:1234/v1"),
            "http://127.0.0.1:1234/v1/chat/completions",
        )

    def test_a_remote_host_must_be_https_on_443_and_reviewed(self) -> None:
        # The remote trust model is unchanged and closed: a non-loopback base URL must
        # be https:443 *and* already be one of transport.OFFICIAL_ENDPOINTS. A generic
        # gateway is therefore refused at construction rather than dialled — the
        # operator cannot add an arbitrary remote destination through this field.
        for base in (
            "https://gateway.example.com/v1",       # https:443 but not reviewed
            "http://gateway.example.com/v1",        # plaintext off-local
            "https://gateway.example.com:8443/v1",  # non-443
        ):
            with self.subTest(base=base), self.assertRaises(LlmError):
                openai_compatible_endpoint(base)

    def test_unset_userinfo_query_and_empty_are_refused(self) -> None:
        for base in (
            "",
            "https://key:secret@gateway.example.com/v1",
            "https://gateway.example.com/v1?key=1",
            "https://gateway.example.com/v1#frag",
            "gateway.example.com/v1",
        ):
            with self.subTest(base=base), self.assertRaises(LlmError):
                openai_compatible_endpoint(base)

    def test_the_base_url_and_key_are_read_from_the_environment(self) -> None:
        self.assertEqual(
            openai_compatible_base_url({ENV_OPENAI_COMPATIBLE_BASE_URL: f"  {LOOPBACK} "}),
            LOOPBACK,
        )
        self.assertEqual(openai_compatible_base_url({}), "")
        self.assertEqual(
            openai_compatible_key_from_env({ENV_OPENAI_COMPATIBLE_API_KEY: " s3cret "}),
            "s3cret",
        )
        self.assertEqual(openai_compatible_key_from_env({}), "")


class TestPayloadShape(unittest.TestCase):
    def test_the_payload_forces_the_plan_tool_with_a_string_choice(self) -> None:
        payload = _provider().payload("launch the calculator")
        self.assertEqual(payload["model"], "mist-8b")
        self.assertEqual(payload["tool_choice"], "required")
        tools = payload["tools"]
        self.assertEqual(tools[0]["type"], "function")
        self.assertEqual(tools[0]["function"]["name"], "propose_plan")
        self.assertIn("actions", tools[0]["function"]["parameters"]["properties"])
        roles = [message["role"] for message in payload["messages"]]
        self.assertEqual(roles, ["system", "user"])
        self.assertIn("launch the calculator", payload["messages"][1]["content"])
        self.assertIn("device.app.launch_native", payload["messages"][1]["content"])

    def test_max_tokens_is_capped(self) -> None:
        self.assertEqual(_provider(max_tokens=10_000).payload("x")["max_tokens"], 8192)

    def test_the_system_prompt_says_file_paths_are_relative_to_the_workspace(self) -> None:
        # A live model given no guidance about paths emits "/workspace/x.txt" (meaning a
        # subdirectory, which the engine refuses because create never makes dirs, or an
        # absolute path, which confinement refuses). The prompt must state the convention
        # so a request for a root-level file lands at the root.
        system = _provider().payload("x")["messages"][0]["content"]
        self.assertIn("relative to the workspace root", system)
        self.assertIn("/workspace/", system)  # names the exact wrong form to avoid
        self.assertEqual(_provider(max_tokens=0).payload("x")["max_tokens"], 1)

    def test_the_credential_never_appears_in_the_payload(self) -> None:
        payload = _provider(api_key="sk-secret-value").payload("hi")
        self.assertNotIn("sk-secret-value", json.dumps(payload))


class TestProposalAndUsage(unittest.TestCase):
    def test_a_tool_call_is_parsed_and_usage_is_measured(self) -> None:
        seen: dict[str, Any] = {}

        def poster(**kwargs: Any) -> dict[str, Any]:
            seen.update(kwargs)
            return _tool_answer({"actions": [{"type": "device.app.launch_native",
                                              "parameters": {"app_name": "Calculator"}}]},
                                usage={"total_tokens": 321})

        provider = _provider(poster=poster)
        answer = provider.propose("launch the calculator")
        self.assertEqual(answer["actions"][0]["type"], "device.app.launch_native")
        self.assertEqual(provider.last_usage(), 321)
        self.assertEqual(seen["endpoint"], "http://127.0.0.1:1234/v1/chat/completions")
        # With no key configured there is no Authorization header at all.
        self.assertNotIn("authorization", seen["headers"])

    def test_a_configured_key_is_a_bearer_header_and_never_logged(self) -> None:
        seen: dict[str, Any] = {}

        def poster(**kwargs: Any) -> dict[str, Any]:
            seen.update(kwargs)
            return _tool_answer({"actions": []})

        provider = _provider(poster=poster, api_key="sk-secret-value")
        provider.propose("hi")
        self.assertEqual(seen["headers"]["authorization"], "Bearer sk-secret-value")
        # It is on the wire (the server needs it) but not in the payload or any message.
        self.assertNotIn("sk-secret-value", json.dumps(seen["payload"]))

    def test_no_usage_means_none_not_zero(self) -> None:
        provider = _provider(poster=lambda **_: _tool_answer({"actions": []}, usage=None))
        provider.propose("hi")
        self.assertIsNone(provider.last_usage())


class TestFailureModes(unittest.TestCase):
    def test_server_down_is_an_llm_error(self) -> None:
        def down(**_: Any) -> dict[str, Any]:
            raise TransportError("the model service could not be reached over TLS")

        with self.assertRaises(LlmError) as raised:
            _provider(poster=down).propose("hi")
        self.assertIn("could not be reached", str(raised.exception))

    def test_a_timeout_is_an_llm_error(self) -> None:
        def slow(**_: Any) -> dict[str, Any]:
            raise TimeoutError("read operation timed out")

        with self.assertRaises(LlmError):
            _provider(poster=slow).propose("hi")

    def test_a_prose_answer_without_a_tool_call_is_refused(self) -> None:
        prose = {"choices": [{"message": {"role": "assistant", "content": "sure, here"}}]}
        with self.assertRaises(LlmError) as raised:
            _provider(poster=lambda **_: prose).propose("hi")
        self.assertIn("without calling the propose_plan tool", str(raised.exception))

    def test_a_wrong_tool_name_is_refused(self) -> None:
        answer = _tool_answer({"actions": []}, tool="some_other_tool")
        with self.assertRaises(LlmError):
            _provider(poster=lambda **_: answer).propose("hi")

    def test_non_json_arguments_are_refused_without_echoing_them(self) -> None:
        answer = _tool_answer("this is not json {oops")
        with self.assertRaises(LlmError) as raised:
            _provider(poster=lambda **_: answer).propose("hi")
        message = str(raised.exception)
        self.assertIn("not valid JSON", message)
        self.assertNotIn("oops", message)

    def test_non_object_arguments_are_refused(self) -> None:
        answer = _tool_answer('["a", "list"]')
        with self.assertRaises(LlmError):
            _provider(poster=lambda **_: answer).propose("hi")

    def test_missing_choices_and_missing_message_are_refused(self) -> None:
        for answer in ({}, {"choices": []}, {"choices": [{}]},
                       {"choices": [{"message": {}}]}):
            with self.subTest(answer=answer), self.assertRaises(LlmError):
                _provider(poster=lambda _a=answer, **_: _a).propose("hi")

    def test_the_reason_never_names_the_credential(self) -> None:
        with self.assertRaises(LlmError) as raised:
            _provider(poster=lambda **_: {"choices": []}, api_key="sk-secret-value").propose("hi")
        self.assertNotIn("sk-secret-value", str(raised.exception))


class TestPlannerPoliciesTheAnswer(unittest.TestCase):
    # A request the deterministic planner does not fully settle, so the model is asked
    # (the fallback short-circuits app-launch text and would never call the provider).
    REQUEST = "what is running on this machine?"

    def _planner(self, provider: Any) -> LlmPlanner:
        return LlmPlanner(
            provider=provider,
            fallback=RuleBasedPlanner(),
            known_action=lambda name: name == "process_list",
        )

    def test_an_unregistered_action_is_dropped_and_the_planner_falls_back(self) -> None:
        answer = _tool_answer({"actions": [{"type": "system.wipe", "parameters": {}}]})
        plan = self._planner(_provider(poster=lambda **_: answer)).plan(self.REQUEST)
        notes = " ".join(plan.notes)
        self.assertIn("the model proposed nothing usable", notes)
        self.assertNotIn("planned by openai_compatible", notes)
        self.assertNotIn("system.wipe", [action.type for action in plan.actions])

    def test_a_registered_action_becomes_the_plan(self) -> None:
        answer = _tool_answer({"actions": [{"type": "process_list", "parameters": {}}]})
        plan = self._planner(_provider(poster=lambda **_: answer)).plan(self.REQUEST)
        self.assertEqual([a.type for a in plan.actions], ["process_list"])
        self.assertIn("planned by openai_compatible", " ".join(plan.notes))

    def test_a_failure_falls_back_saying_the_model_did_not_answer(self) -> None:
        def down(**_: Any) -> dict[str, Any]:
            raise TransportError("the model service did not answer in time")

        plan = self._planner(_provider(poster=down)).plan(self.REQUEST)
        notes = " ".join(plan.notes)
        self.assertIn("the model did not answer this request", notes)
        self.assertIn("deterministic planner answered instead", notes)


class TestBuilders(unittest.TestCase):
    def test_without_a_base_url_there_is_no_provider_and_the_reason_names_it(self) -> None:
        provider, reason = build_provider(LlmConfig(provider="openai_compatible"), environ={})
        self.assertIsNone(provider)
        self.assertIn(ENV_OPENAI_COMPATIBLE_BASE_URL, reason)
        self.assertIn("deterministic planner", reason)

    def test_a_refused_endpoint_is_a_stated_reason(self) -> None:
        provider, reason = build_provider(
            LlmConfig(provider="openai_compatible"),
            environ={ENV_OPENAI_COMPATIBLE_BASE_URL: "http://gateway.example.com/v1"},
        )
        self.assertIsNone(provider)
        self.assertIn("refused", reason)

    def test_a_loopback_endpoint_yields_a_provider(self) -> None:
        provider, reason = build_provider(
            LlmConfig(provider="openai_compatible", model="mist-8b"),
            environ={ENV_OPENAI_COMPATIBLE_BASE_URL: LOOPBACK},
        )
        self.assertEqual(reason, "")
        assert isinstance(provider, OpenAICompatibleProvider)
        self.assertEqual(provider.base_url, LOOPBACK)
        self.assertEqual(provider.model, "mist-8b")

    def test_the_key_is_read_from_the_environment_and_kept_out_of_the_reason(self) -> None:
        provider, reason = build_provider(
            LlmConfig(provider="openai_compatible"),
            environ={ENV_OPENAI_COMPATIBLE_BASE_URL: LOOPBACK,
                     ENV_OPENAI_COMPATIBLE_API_KEY: "sk-secret-value"},
        )
        self.assertNotIn("sk-secret-value", reason)
        assert isinstance(provider, OpenAICompatibleProvider)
        self.assertEqual(provider.api_key, "sk-secret-value")
        self.assertNotIn("sk-secret-value", json.dumps(provider.payload("hi")))

    def test_the_switch_is_wired_with_the_compatible_endpoint(self) -> None:
        from actionmesh.voiceos.llm import RoutedProvider
        from actionmesh.voiceos.trust_switch import TrustSwitch

        provider, _ = build_provider(
            LlmConfig(provider="openai_compatible"),
            environ={ENV_OPENAI_COMPATIBLE_BASE_URL: LOOPBACK},
            switch=TrustSwitch(),
        )
        self.assertIsInstance(provider, RoutedProvider)

    def test_build_analyst_resolves_the_compatible_endpoint(self) -> None:
        analyst, reason = build_analyst(
            LlmConfig(provider="openai_compatible"),
            environ={ENV_OPENAI_COMPATIBLE_BASE_URL: LOOPBACK},
        )
        self.assertEqual(reason, "")
        assert isinstance(analyst, OpenAICompatibleAnalyst)

    def test_build_analyst_without_a_base_url_refuses(self) -> None:
        analyst, reason = build_analyst(LlmConfig(provider="openai_compatible"), environ={})
        self.assertIsNone(analyst)
        self.assertIn(ENV_OPENAI_COMPATIBLE_BASE_URL, reason)


class TestAnalyst(unittest.TestCase):
    def test_explain_returns_the_tool_call_and_measures_usage(self) -> None:
        answer = _tool_answer({"finding": "the service exited"}, tool="diagnose",
                              usage={"total_tokens": 99})
        analyst = OpenAICompatibleAnalyst(
            name="openai_compatible", model="mist-8b", base_url=LOOPBACK,
            poster=lambda **_: answer,
        )
        result = analyst.explain(AnalysisRequest(question="why?", excerpt="line one"))
        self.assertEqual(result, {"finding": "the service exited"})
        self.assertEqual(analyst.last_usage(), 99)

    def test_the_anthropic_analyst_is_not_reached_for_the_compatible_provider(self) -> None:
        analyst, _ = build_analyst(
            LlmConfig(provider="openai_compatible"),
            environ={ENV_OPENAI_COMPATIBLE_BASE_URL: LOOPBACK},
        )
        self.assertNotIsInstance(analyst, AnthropicAnalyst)


if __name__ == "__main__":  # pragma: no cover
    unittest.main()
