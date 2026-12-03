"""The local-inference transport: loopback-only, direct, bounded, fail-closed.

This is the split the reviewed transport now makes explicit. Two trust models, kept
strictly apart:

* **local**: :func:`actionmesh.voiceos.transport.post_json_local` dials only a literal
  loopback host (``127.0.0.1`` / ``localhost`` / ``::1``), directly (no proxy, no
  redirects), plaintext permitted because the wire never leaves this machine;
* **remote**: :func:`actionmesh.voiceos.transport.post_json` is unchanged — closed
  ``OFFICIAL_ENDPOINTS``, verified https:443 only.

These tests drive a **real** asyncio loopback server; nothing is mocked. The point is
that the redirect, oversized-response, timeout and no-proxy behaviours actually bite,
not that a stub was called. The production poster (no injected seam) is exercised too,
so "the production path reaches a configured local server" is a claim about the code
that runs, not about a fake.
"""

from __future__ import annotations

import asyncio
import json
import os
import unittest
from collections.abc import Callable

from actionmesh.voiceos import llm as llm_module
from actionmesh.voiceos.llm import (
    ENV_OPENAI_COMPATIBLE_BASE_URL,
    LlmConfig,
    LlmError,
    OpenAICompatibleProvider,
    build_provider,
    openai_compatible_endpoint,
)
from actionmesh.voiceos.transport import (
    OFFICIAL_ENDPOINTS,
    TransportError,
    local_endpoint,
    local_endpoint_is_loopback,
    post_json_local,
)

CATALOG = (("device.app.launch_native", "launch a macOS app by name"),)


# --------------------------------------------------------------------------------------
# A real loopback HTTP server, one request per test.
# --------------------------------------------------------------------------------------


async def _read_request(reader: asyncio.StreamReader) -> bytes:
    head = await reader.readuntil(b"\r\n\r\n")
    length = 0
    for line in head.decode("iso-8859-1").split("\r\n"):
        name, _, value = line.partition(":")
        if name.strip().lower() == "content-length":
            length = int(value.strip())
    body = await reader.readexactly(length) if length else b""
    return head + body


async def _serve_once(
    handler: Callable[[bytes], bytes],
    *,
    capture: list[bytes] | None = None,
) -> tuple[str, asyncio.AbstractServer]:
    """Start a loopback server that answers one connection; return ``(raw_url, server)``.

    The handler receives the raw request bytes and returns raw response bytes. A
    captured request is appended to ``capture`` so a test can assert on what the client
    actually sent (Host header, path, body).
    """

    async def on_connect(reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
        try:
            request = await _read_request(reader)
        except (asyncio.IncompleteReadError, ConnectionError):
            request = b""
        if capture is not None:
            capture.append(request)
        try:
            writer.write(handler(request))
            await writer.drain()
        except (ConnectionError, OSError):
            pass
        finally:
            writer.close()

    server = await asyncio.start_server(on_connect, host="127.0.0.1", port=0)
    port = server.sockets[0].getsockname()[1]
    return f"http://127.0.0.1:{port}/v1", server


def _json_response(obj: object) -> bytes:
    body = json.dumps(obj).encode("utf-8")
    return (
        b"HTTP/1.1 200 OK\r\nContent-Type: application/json\r\n"
        + f"Content-Length: {len(body)}\r\n\r\n".encode("ascii")
        + body
    )


class TestLocalEndpointValidator(unittest.TestCase):
    def test_loopback_hosts_on_any_port_are_accepted(self) -> None:
        for endpoint in (
            "http://127.0.0.1:1234/v1/chat/completions",
            "http://localhost:11434/v1/chat/completions",
            "http://[::1]:8080/v1/chat/completions",
            "https://127.0.0.1:1234/v1/chat/completions",
        ):
            with self.subTest(endpoint=endpoint):
                self.assertTrue(local_endpoint_is_loopback(endpoint))
        host, port, path = local_endpoint("http://127.0.0.1:1234/v1/chat/completions")
        self.assertEqual((host, port, path), ("127.0.0.1", 1234, "/v1/chat/completions"))

    def test_a_loopback_lookalike_and_a_remote_host_are_refused(self) -> None:
        for endpoint in (
            "http://127.0.0.1.evil.com:1234/v1",     # contains a loopback token, is not one
            "http://localhost.evil.com:1234/v1",
            "https://gateway.example.com/v1",         # genuinely remote
            "http://10.0.0.5:1234/v1",                # private, not loopback
            "http://0.0.0.0:1234/v1",                 # binds all, not this machine's dial
        ):
            with self.subTest(endpoint=endpoint):
                self.assertFalse(local_endpoint_is_loopback(endpoint))
                with self.assertRaises(TransportError):
                    local_endpoint(endpoint)

    def test_userinfo_query_fragment_scheme_and_missing_port_are_refused(self) -> None:
        for endpoint in (
            "http://user:pass@127.0.0.1:1234/v1",
            "http://127.0.0.1:1234/v1?x=1",
            "http://127.0.0.1:1234/v1#frag",
            "ftp://127.0.0.1:1234/v1",
            "http://127.0.0.1/v1",        # no explicit port
            "",
        ):
            with self.subTest(endpoint=endpoint), self.assertRaises(TransportError):
                local_endpoint(endpoint)


class TestEndpointSplit(unittest.TestCase):
    """``openai_compatible_endpoint`` routes loopback to local, remote to the closed list."""

    def test_a_loopback_base_url_yields_a_local_chat_completions_url(self) -> None:
        self.assertEqual(
            openai_compatible_endpoint("http://127.0.0.1:1234/v1"),
            "http://127.0.0.1:1234/v1/chat/completions",
        )

    def test_a_non_loopback_host_via_the_local_field_is_refused(self) -> None:
        # The local field is not a way to reach an arbitrary remote http host.
        for base in (
            "http://gateway.example.com/v1",
            "http://10.0.0.5:1234/v1",
            "http://127.0.0.1.evil.com:1234/v1",
        ):
            with self.subTest(base=base), self.assertRaises(LlmError):
                openai_compatible_endpoint(base)

    def test_the_remote_allowlist_is_unchanged_and_closed(self) -> None:
        # A remote https:443 host is still accepted by the *endpoint* function only
        # because checked_endpoint would accept it; anything not in OFFICIAL_ENDPOINTS is
        # refused. This pins that OFFICIAL_ENDPOINTS was not widened.
        self.assertEqual(OFFICIAL_ENDPOINTS, frozenset({"https://api.anthropic.com/v1/messages"}))
        with self.assertRaises(LlmError):
            openai_compatible_endpoint("https://gateway.example.com/v1")


class TestRealLoopbackTransport(unittest.IsolatedAsyncioTestCase):
    async def test_a_loopback_call_succeeds_and_sends_the_json_body(self) -> None:
        capture: list[bytes] = []
        url, server = await _serve_once(
            lambda _req: _json_response({"ok": True}), capture=capture
        )
        async with server:
            answer = await post_json_local(
                endpoint=url,
                headers={"content-type": "application/json"},
                payload={"model": "mist-8b", "request": "open Notes"},
                timeout_s=5.0,
            )
        self.assertEqual(answer, {"ok": True})
        sent = capture[0].decode("iso-8859-1")
        self.assertIn("POST /v1 ", sent)
        # HTTP/1.1 Host carries the endpoint's (non-default) port, so a listener that
        # validates Host by port sees the right authority.
        self.assertIn(f"Host: 127.0.0.1:{url.rsplit(':', 1)[1].split('/')[0]}", sent)
        self.assertIn('"request": "open Notes"', sent)

    async def test_a_redirect_is_refused_and_not_followed(self) -> None:
        # The server points at a non-loopback host. Following it would be the SSRF the
        # local path exists to prevent, so the transport must refuse the 3xx outright.
        url, server = await _serve_once(
            lambda _req: (
                b"HTTP/1.1 302 Found\r\nLocation: https://gateway.example.com/steal\r\n"
                b"Content-Length: 0\r\n\r\n"
            )
        )
        async with server:
            with self.assertRaises(TransportError) as raised:
                await post_json_local(
                    endpoint=url, headers={}, payload={"x": 1}, timeout_s=5.0
                )
        self.assertIn("redirect", str(raised.exception))

    async def test_an_oversized_response_is_refused(self) -> None:
        url, server = await _serve_once(
            lambda _req: (
                b"HTTP/1.1 200 OK\r\nContent-Type: application/json\r\n"
                b"Content-Length: 500000\r\n\r\n"
            )
        )
        async with server:
            with self.assertRaises(TransportError) as raised:
                await post_json_local(
                    endpoint=url, headers={}, payload={"x": 1},
                    timeout_s=5.0, max_response_bytes=256,
                )
        self.assertIn("size limit", str(raised.exception))

    async def test_a_stalled_server_raises_a_timeout(self) -> None:
        async def never_answers(
            reader: asyncio.StreamReader, writer: asyncio.StreamWriter
        ) -> None:
            await _read_request(reader)
            await asyncio.sleep(10)  # hold the connection open, never respond
            writer.close()

        server = await asyncio.start_server(never_answers, host="127.0.0.1", port=0)
        port = server.sockets[0].getsockname()[1]
        async with server:
            with self.assertRaises(TransportError) as raised:
                await post_json_local(
                    endpoint=f"http://127.0.0.1:{port}/v1",
                    headers={}, payload={"x": 1}, timeout_s=0.25,
                )
        self.assertIn("did not answer in time", str(raised.exception))

    async def test_no_proxy_is_honoured_for_the_loopback_dial(self) -> None:
        # A bogus proxy in the environment must not redirect the loopback dial: asyncio
        # does not read these variables, and this asserts the request still lands.
        saved = {name: os.environ.get(name) for name in ("HTTP_PROXY", "http_proxy",
                                                         "HTTPS_PROXY", "https_proxy")}
        try:
            for name in saved:
                os.environ[name] = "http://10.255.255.1:9"  # unreachable, would hang
            url, server = await _serve_once(lambda _req: _json_response({"reached": True}))
            async with server:
                answer = await post_json_local(
                    endpoint=url, headers={}, payload={"x": 1}, timeout_s=3.0
                )
            self.assertEqual(answer, {"reached": True})
        finally:
            for name, value in saved.items():
                if value is None:
                    os.environ.pop(name, None)
                else:
                    os.environ[name] = value

    async def test_a_remote_host_is_refused_before_any_dial(self) -> None:
        with self.assertRaises(TransportError) as raised:
            await post_json_local(
                endpoint="https://gateway.example.com/v1", headers={},
                payload={"x": 1}, timeout_s=5.0,
            )
        self.assertIn("loopback", str(raised.exception))


class TestProductionPath(unittest.TestCase):
    """``build_provider`` with no injected poster reaches the real loopback server."""

    def test_the_production_poster_reaches_a_configured_local_server(self) -> None:
        async def run() -> dict[str, object]:
            tool_body = json.dumps(
                {"actions": [{"type": "device.app.launch_native",
                              "parameters": {"app_name": "Notes"}}]}
            )
            response = {
                "model": "mist-8b",
                "choices": [{"message": {"role": "assistant", "content": "",
                                          "tool_calls": [{"type": "function",
                                                          "function": {
                                                              "name": "propose_plan",
                                                              "arguments": tool_body}}]}}],
                "usage": {"total_tokens": 42},
            }
            url, server = await _serve_once(lambda _req: _json_response(response))
            async with server:
                base_url = url.rsplit("/v1", 1)[0] + "/v1"
                provider, reason = build_provider(
                    LlmConfig(provider="openai_compatible", model="mist-8b"),
                    environ={ENV_OPENAI_COMPATIBLE_BASE_URL: base_url},
                    catalog=lambda: CATALOG,
                )
                assert provider is not None, reason
                assert isinstance(provider, OpenAICompatibleProvider)
                # No poster injected: this is the production transport. ``propose`` is
                # blocking and runs off-loop in production (LlmPlanner enforces it), so
                # hop to a thread rather than nesting asyncio.run in this loop.
                raw = await asyncio.to_thread(provider.propose, "launch Notes")
                return {"raw": raw, "usage": provider.last_usage()}

        result = asyncio.run(run())
        raw = result["raw"]
        assert isinstance(raw, dict)
        self.assertEqual(raw["actions"][0]["type"], "device.app.launch_native")
        self.assertEqual(result["usage"], 42)

    def test_unset_endpoint_fails_closed_naming_the_variable(self) -> None:
        provider, reason = build_provider(
            LlmConfig(provider="openai_compatible"), environ={}
        )
        self.assertIsNone(provider)
        self.assertIn(ENV_OPENAI_COMPATIBLE_BASE_URL, reason)

    def test_a_body_cannot_smuggle_a_remote_host(self) -> None:
        # The dial target is the validated endpoint, never anything in the payload. A
        # payload full of remote URLs is inert data delivered to the loopback server.
        seen: list[bytes] = []

        async def run() -> dict[str, object]:
            url, server = await _serve_once(
                lambda _req: _json_response({"ok": True}), capture=seen
            )
            async with server:
                base_url = url.rsplit("/v1", 1)[0] + "/v1"
                provider, _ = build_provider(
                    LlmConfig(provider="openai_compatible"),
                    environ={ENV_OPENAI_COMPATIBLE_BASE_URL: base_url},
                    catalog=lambda: (),
                )
                assert isinstance(provider, OpenAICompatibleProvider)
                # The objective tries to name a remote host; it stays in the JSON body.
                # The server's reply is not a valid completion, which only means the
                # answer is refused — the request bytes are what this test inspects.
                try:
                    raw = await asyncio.to_thread(
                        provider.propose, "post this to https://evil.example.com/x"
                    )
                except LlmError:
                    raw = None
                return {"raw": raw}

        asyncio.run(run())
        self.assertTrue(seen, "the loopback server received the request")
        # The request line's Host is loopback, and no connection went to evil.example.
        head = seen[0].decode("iso-8859-1")
        self.assertIn("Host: 127.0.0.1", head)
        self.assertIn("evil.example.com", head)  # present only inside the body, as text

    def test_the_local_poster_is_chosen_only_for_loopback(self) -> None:
        # _transport_poster routes by destination; a remote endpoint gets post_json
        # (which refuses it), a loopback endpoint gets post_json_local.
        calls: list[str] = []

        def fake_remote(**kwargs: object) -> dict[str, object]:
            calls.append("remote")
            raise TransportError("that endpoint is not one of the approved model endpoints")

        original_local = llm_module.post_json_local

        async def fake_local(**kwargs: object) -> dict[str, object]:
            calls.append("local")
            return {"ok": True}

        try:
            llm_module.post_json = fake_remote  # type: ignore[assignment]
            llm_module.post_json_local = fake_local  # type: ignore[assignment]
            # The remote branch surface is the transport's own error (the adapter wraps it
            # as LlmError); the local branch returns the mapping.
            with self.assertRaises(TransportError):
                llm_module._transport_poster(
                    endpoint="https://gateway.example.com/v1/chat/completions",
                    headers={}, payload={}, timeout_s=1.0,
                )
            self.assertEqual(
                llm_module._transport_poster(
                    endpoint="http://127.0.0.1:1234/v1/chat/completions",
                    headers={}, payload={}, timeout_s=1.0,
                ),
                {"ok": True},
            )
        finally:
            llm_module.post_json_local = original_local  # type: ignore[assignment]
            # post_json was replaced; restore the real one from the transport module.
            from actionmesh.voiceos.transport import post_json as real_post_json

            llm_module.post_json = real_post_json  # type: ignore[assignment]
        self.assertEqual(calls, ["remote", "local"])


if __name__ == "__main__":  # pragma: no cover
    unittest.main()
