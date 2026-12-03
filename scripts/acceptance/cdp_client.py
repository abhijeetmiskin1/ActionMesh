"""A minimal stdlib CDP client: connect to a Chrome DevTools page target over WebSocket
and evaluate JavaScript in the real packaged renderer.

No third-party dependency. Implements just enough RFC 6455 (client frames, masked
text + close) and the CDP `Runtime.evaluate` method. Used by the packaged UI acceptance
to drive the actual window the user sees, not a fixture.
"""

from __future__ import annotations

import base64
import json
import os
import socket
import struct
import sys
import urllib.request


def page_ws_url(port: int) -> str:
    targets = json.load(urllib.request.urlopen(f"http://127.0.0.1:{port}/json/list", timeout=3))
    for target in targets:
        if target.get("type") == "page":
            return target["webSocketDebuggerUrl"]
    raise SystemExit("no page target found")


def _handshake(sock: socket.socket, host: str, port: int, path: str) -> None:
    key = base64.b64encode(os.urandom(16)).decode()
    request = (
        f"GET {path} HTTP/1.1\r\n"
        f"Host: {host}:{port}\r\n"
        "Upgrade: websocket\r\n"
        "Connection: Upgrade\r\n"
        f"Sec-WebSocket-Key: {key}\r\n"
        "Sec-WebSocket-Version: 13\r\n\r\n"
    )
    sock.sendall(request.encode())
    buffer = b""
    while b"\r\n\r\n" not in buffer:
        chunk = sock.recv(4096)
        if not chunk:
            raise SystemExit("handshake closed")
        buffer += chunk
    if b"101" not in buffer.split(b"\r\n", 1)[0]:
        raise SystemExit(f"handshake rejected: {buffer[:120]!r}")


def _send(sock: socket.socket, message: str) -> None:
    payload = message.encode()
    length = len(payload)
    mask = os.urandom(4)
    header = bytearray([0x81])
    if length < 126:
        header.append(0x80 | length)
    elif length < 65536:
        header.append(0x80 | 126)
        header += struct.pack(">H", length)
    else:
        header.append(0x80 | 127)
        header += struct.pack(">Q", length)
    header += mask
    masked = bytes(byte ^ mask[i % 4] for i, byte in enumerate(payload))
    sock.sendall(bytes(header) + masked)


def _recv_exact(sock: socket.socket, count: int) -> bytes:
    buffer = b""
    while len(buffer) < count:
        chunk = sock.recv(count - len(buffer))
        if not chunk:
            raise SystemExit("socket closed")
        buffer += chunk
    return buffer


def _recv(sock: socket.socket) -> str:
    while True:
        first = _recv_exact(sock, 2)
        opcode = first[0] & 0x0F
        masked = bool(first[1] & 0x80)
        length = first[1] & 0x7F
        if length == 126:
            length = struct.unpack(">H", _recv_exact(sock, 2))[0]
        elif length == 127:
            length = struct.unpack(">Q", _recv_exact(sock, 8))[0]
        mask = _recv_exact(sock, 4) if masked else b""
        data = _recv_exact(sock, length)
        if masked:
            data = bytes(byte ^ mask[i % 4] for i, byte in enumerate(data))
        if opcode == 0x8:  # close
            raise SystemExit("closed")
        if opcode in (0x1, 0x2):  # text / binary
            return data.decode(errors="replace")
        # ping/pong/continuation: ignore and read on


class Cdp:
    def __init__(self, port: int) -> None:
        url = page_ws_url(port)
        path = url.split(str(port), 1)[1]
        self.sock = socket.create_connection(("127.0.0.1", port), timeout=10)
        _handshake(self.sock, "127.0.0.1", port, path)
        self._id = 0

    def evaluate(self, expression: str, *, await_promise: bool = True, timeout_ms: int = 5000):
        self._id += 1
        request = {
            "id": self._id,
            "method": "Runtime.evaluate",
            "params": {
                "expression": expression,
                "returnByValue": True,
                "awaitPromise": await_promise,
                "userGesture": True,
            },
        }
        _send(self.sock, json.dumps(request))
        while True:
            message = json.loads(_recv(self.sock))
            if message.get("id") != self._id:
                continue
            if "error" in message:
                raise SystemExit(f"CDP error: {message['error']}")
            result = message.get("result", {}).get("result", {})
            if result.get("subtype") == "error":
                raise SystemExit(f"JS error: {result.get('description')}")
            return result.get("value")

    def close(self) -> None:
        try:
            _send(self.sock, json.dumps({"id": 0, "method": "Runtime.terminateExecution"}))
        finally:
            self.sock.close()


if __name__ == "__main__":
    port = int(sys.argv[1]) if len(sys.argv) > 1 else 9333
    client = Cdp(port)
    try:
        print(client.evaluate(sys.argv[2] if len(sys.argv) > 2 else "document.title"))
    finally:
        client.close()
