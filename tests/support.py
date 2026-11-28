"""Shared test support.

One helper, because a request body may no longer supply the policy it is judged by:
:func:`actionmesh.api._context` refuses `policy` in a payload and every consequential
route runs under the deployment's standing policy. A test that wants an action to be
allowed has to set up what a real deployment would — a policy file and a consent — rather
than asking the request to authorize itself.

Before this, twenty call sites each wrote `{"policy": {"rules": [...allow...]}}` into the
body. That is exactly the self-authorization the route now refuses, so the setup lives
here once instead of being re-invented per test.
"""

from __future__ import annotations

import json
import tempfile
from pathlib import Path
from typing import Any


def standing_policy(*allows: str, default: str = "deny") -> str:
    """Write a policy file permitting each action in ``allows``; return its path.

    ``default`` is what an unlisted action falls through to. It is ``deny`` unless a
    test is specifically about fail-open behaviour, because a policy that allows by
    default is not the shape this product ships.
    """
    path = Path(tempfile.mkdtemp(prefix="test-policy-")) / "policy.json"
    path.write_text(
        json.dumps({
            "rules": [{"action": name, "decision": "allow"} for name in allows],
            "default_decision": default,
        }),
        encoding="utf-8",
    )
    return str(path)


def install_policy(monkeypatch: Any, *allows: str, default: str = "deny") -> str:
    """Set ``ACTIONMESH_POLICY_FILE`` for one test, and return the policy object.

    ``monkeypatch`` rather than ``os.environ`` so the variable cannot outlive the test:
    setting it directly once leaked into every later file in the same run, which is how a
    suite passes alone and fails together.
    """
    path = standing_policy(*allows, default=default)
    monkeypatch.setenv("ACTIONMESH_POLICY_FILE", path)
    return path


def install_policy_for_class(testcase: Any, *allows: str, default: str = "deny") -> None:
    """Install a standing policy around a ``setUpClass``/``tearDownClass`` test.

    For a class-level client, where ``monkeypatch`` has no per-test fixture. The prior
    value is restored in ``tearDownClass``, so the variable cannot leak into another file
    — the failure mode ``install_policy`` exists to prevent.
    """
    import os

    path = standing_policy(*allows, default=default)
    testcase._prior_policy = os.environ.get("ACTIONMESH_POLICY_FILE")
    os.environ["ACTIONMESH_POLICY_FILE"] = path


def restore_policy_for_class(testcase: Any) -> None:
    import os

    prior = getattr(testcase, "_prior_policy", None)
    if prior is None:
        os.environ.pop("ACTIONMESH_POLICY_FILE", None)
    else:
        os.environ["ACTIONMESH_POLICY_FILE"] = prior


__all__ = [
    "install_policy",
    "install_policy_for_class",
    "restore_policy_for_class",
    "standing_policy",
]