"""Test-wide defaults.

**A permissive standing policy, unless a test says otherwise.**

Runs now go through the deployment's standing policy: an empty policy is an operator who
has allowed nothing, and it is refused. That is the right behaviour and it is what the
security tests assert. But most suites here are about something else — a session
running, a plugin returning a value — and they were written before the policy was the
only authority. Installing a policy that allows everything keeps their subject intact.

A test that is *about* the policy installs its own with :func:`tests.support.install_policy`
(or by setting the variable), and that wins for that test. The point of the default is
that "no policy configured" should not be the silent state of every unrelated test: it
is a real deployment condition, and it belongs in a test that means to exercise it.
"""

from __future__ import annotations

import pytest

from tests.support import standing_policy

#: The actions the suites exercise. Listed so the default is a policy rather than a
#: wildcard: a capability that appears here did not sneak in under a catch-all.
_TEST_ALLOWED_ACTIONS = (
    # messaging, payments, the fixture capabilities
    "message.send", "payment.prepare", "payment.confirm", "file.share",
    # files
    "device.file.list", "device.file.read", "device.file.write", "device.file.delete",
    "device.files.list", "device.files.search", "device.files.read", "device.files.info",
    "device.files.open", "device.files.hash", "device.files.create", "device.files.edit",
    "device.files.copy", "device.files.rename", "device.files.move", "device.files.trash",
    "device.files.preview_plan", "device.files.compare",
    # processes, servers, projects
    "device.process.list", "device.process.start", "device.process.stop",
    "device.process.logs",
    "device.server.start", "device.server.stop", "device.server.status",
    "device.service.restart",
    "device.project.list", "device.project.status", "device.project.open",
    "device.ide.list", "device.ide.open", "device.ide.command",
    "device.terminal.execute",
    # native apps, screen, gui
    "device.app.launch_native", "device.app.status_native",
    "device.app.open", "device.app.close",
    "device.screen.capture", "device.screen.inspect",
    "device.gui.click", "device.gui.type", "device.gui.scroll",
    # media, browser, connectors
    "media.status", "media.play", "media.pause", "media.next", "media.previous",
    "media.volume", "media.open_file", "media.open_url",
    "github.read", "github.repositories.search", "github.issues.list",
    # the controlled browser
    "browser.open", "browser.navigate", "browser.search", "browser.inspect",
    "browser.snapshot", "browser.click", "browser.type", "browser.select",
    "browser.scroll", "browser.back", "browser.forward", "browser.refresh",
    "browser.wait", "browser.stop",
    # ordering / booking fixtures
    "order.place", "booking.submit",
    # web search (a model-proposed read capability in the pipeline suites)
    "search.web", "calendar.create", "calendar.write",
)


@pytest.fixture(autouse=True)
def _default_standing_policy(monkeypatch, request):
    """Install a permissive policy unless the test set its own.

    A test that already sets ``ACTIONMESH_POLICY_FILE`` keeps it: this only fills in the
    absence, so a suite about the policy is never quietly given a permissive one.
    """
    import os

    if os.environ.get("ACTIONMESH_POLICY_FILE"):
        return
    monkeypatch.setenv("ACTIONMESH_POLICY_FILE", standing_policy(*_TEST_ALLOWED_ACTIONS))
    del request