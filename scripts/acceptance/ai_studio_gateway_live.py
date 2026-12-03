"""AI Studio gateway acceptance: the authentication matrix the directive asks for.

Checks, against the REAL gateway on 127.0.0.1 (never a mock):
  * no Authorization header          -> 401 (controlled)
  * syntactically invalid bearer      -> 401 (controlled)
  * a structurally valid but WRONG    -> 401 (controlled)
    bearer token (random hex)
  * the owner's real token            -> 200 on /api/status, /api/whoami

The token is loaded from the owner's token file and is NEVER printed, echoed, or put
in an error string. Auth is never disabled to force a 200.

Exit 0 if every case behaves; 1 otherwise. Skips (exit 0) if the gateway is not up.
"""

from __future__ import annotations

import json
import os
import secrets
import sys
import urllib.error
import urllib.request

BASE = os.environ.get("AI_STUDIO_URL", "http://127.0.0.1:17801")
TOKEN_FILE = os.environ.get(
    "AI_STUDIO_TOKEN_FILE", os.path.expanduser("~/AI-Studio/config/api_token")
)


def call(path: str, bearer: str | None) -> tuple[int, dict]:
    headers = {}
    if bearer is not None:
        headers["Authorization"] = "Bearer " + bearer
    request = urllib.request.Request(BASE.rstrip("/") + path, headers=headers)
    try:
        with urllib.request.urlopen(request, timeout=10) as response:
            return response.status, json.loads(response.read() or b"{}")
    except urllib.error.HTTPError as exc:
        try:
            return exc.code, json.loads(exc.read() or b"{}")
        except ValueError:
            return exc.code, {}
    except Exception as exc:  # connection refused etc.
        return 0, {"error": type(exc).__name__}


def main() -> int:
    if call("/api/status", None)[0] == 0:
        print("SKIP AI Studio gateway not reachable at", BASE)
        return 0

    try:
        with open(TOKEN_FILE, encoding="utf-8") as handle:
            real = handle.read().strip()
    except OSError:
        print("FAIL cannot read owner token file (gateway token required)")
        return 1
    if not real:
        print("FAIL owner token file is empty")
        return 1

    # A wrong-but-well-formed credential: 64 hex chars, never derived from the real one.
    wrong = secrets.token_hex(32)

    cases: list[tuple[str, str | None, int, str]] = [
        ("no header", None, 401, "/api/status"),
        ("invalid bearer (not a token)", "not-a-real-token", 401, "/api/status"),
        ("wrong well-formed bearer", wrong, 401, "/api/status"),
        ("real token -> status", real, 200, "/api/status"),
        ("real token -> whoami", real, 200, "/api/whoami"),
        ("no header on jobs", None, 401, "/api/jobs"),
    ]

    ok = True
    rows = []
    for label, bearer, want, path in cases:
        status, body = call(path, bearer)
        passed = status == want
        # For the negative cases the body must be a controlled error, not a crash.
        if want == 401 and passed:
            passed = body.get("ok") is False or "error" in body or "detail" in body
        ok = ok and passed
        rows.append({"case": label, "path": path, "status": status, "want": want,
                     "pass": passed,
                     "body_keys": sorted(body.keys()) if isinstance(body, dict) else None})

    # Confirm the master token really is master-scoped without exposing it.
    who_status, who = call("/api/whoami", real)
    master = bool(who.get("master")) if who_status == 200 else None

    print(json.dumps({"base": BASE, "cases": rows, "master": master,
                      "all_pass": ok}, indent=2))
    return 0 if ok and master else 1


if __name__ == "__main__":
    sys.exit(main())