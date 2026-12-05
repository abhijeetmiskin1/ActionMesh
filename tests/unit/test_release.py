"""C15 release smoke test."""

from __future__ import annotations

import importlib.util
import unittest
from pathlib import Path

from fastapi.testclient import TestClient

from actionmesh.api import create_app

ROOT = Path(__file__).resolve().parents[2]


def _bundle_runtime():
    """The packaging script, imported without running its CLI."""
    spec = importlib.util.spec_from_file_location(
        "bundle_runtime_under_test", ROOT / "scripts" / "bundle_runtime.py"
    )
    module = importlib.util.module_from_spec(spec)
    assert spec.loader is not None
    spec.loader.exec_module(module)
    return module


class TestReleaseSmoke(unittest.TestCase):
    def test_dashboard_and_execution_workflow(self) -> None:
        client = TestClient(create_app())
        self.assertEqual(client.get("/health").status_code, 200)
        dashboard = client.get("/dashboard")
        self.assertEqual(dashboard.status_code, 200)
        self.assertIn("ActionMesh", dashboard.text)
        self.assertIn("Recent executions", dashboard.text)
        self.assertIn("EventSource('/events')", dashboard.text)
        self.assertEqual(client.get("/capabilities").status_code, 200)
        self.assertEqual(client.get("/metrics").status_code, 200)


class TestRuntimeDependenciesAreLocked(unittest.TestCase):
    """R9: a rebuild must ship the versions this repository tested against.

    Measured drift: the accepted release carried ``fastapi 0.162.2``, while a
    fresh resolve of the same ``>=0.115`` range produced ``0.165.2``.
    """

    def test_a_lockfile_is_committed(self) -> None:
        self.assertTrue((ROOT / "uv.lock").exists(), "uv.lock must be committed")

    def test_the_lock_pins_the_versions_the_project_imports(self) -> None:
        text = (ROOT / "uv.lock").read_text(encoding="utf-8")
        for package in ("fastapi", "starlette", "pydantic", "uvicorn"):
            self.assertIn(f'name = "{package}"', text)

    def test_the_runtime_closure_excludes_dev_tools(self) -> None:
        locked = _bundle_runtime().locked_runtime_requirements()
        self.assertIsNotNone(locked)
        names = {entry.split("==")[0] for entry in locked}
        self.assertTrue({"fastapi", "uvicorn", "starlette", "pydantic"} <= names)
        for dev_only in ("pytest", "ruff", "mypy", "httpx"):
            self.assertNotIn(dev_only, names, f"{dev_only} is a dev tool, not runtime")

    def test_every_runtime_pin_is_an_exact_version(self) -> None:
        for entry in _bundle_runtime().locked_runtime_requirements():
            name, _, version = entry.partition("==")
            self.assertTrue(name and version, entry)
            self.assertRegex(version, r"^\d", entry)


if __name__ == "__main__":
    unittest.main()
