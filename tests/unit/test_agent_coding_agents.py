"""Codex CLI discovery is read-only, allowlist-gated, and separate from IDEs."""

from __future__ import annotations

import os
import stat
import tempfile
import unittest
from unittest.mock import patch

from actionmesh.agent.commands import CommandPolicy
from actionmesh.agent.ides import CodexCliDiscovery
from actionmesh.agent.runner import CommandOutcome
from actionmesh.core.executor.serialization import safe_result_view


class _Runner:
    def __init__(self) -> None:
        self.arguments: list[tuple[str, ...]] = []

    async def run(self, decision: object, *, timeout_s: float) -> CommandOutcome:
        args = decision.arguments  # type: ignore[attr-defined]
        self.arguments.append(tuple(args))
        if args == ('--version',):
            return CommandOutcome(0, stdout='codex-cli 0.167.0-test\n')
        if args == ('exec', '--help'):
            return CommandOutcome(
                0,
                stdout='--sandbox read-only --worktree --json output\n',
            )
        if args == ('login', 'status'):
            return CommandOutcome(0, stdout='Logged in using ChatGPT\n')
        raise AssertionError(f'unexpected Codex probe {args!r}')


class TestCodexCliDiscovery(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self) -> None:
        self.temp = tempfile.TemporaryDirectory()
        self.binary = os.path.join(self.temp.name, 'codex')
        with open(self.binary, 'w', encoding='utf-8') as handle:
            handle.write('#!/bin/sh\nexit 0\n')
        os.chmod(self.binary, stat.S_IRWXU)
        self.original_path = os.environ.get('PATH', '')
        os.environ['PATH'] = self.temp.name + os.pathsep + self.original_path
        self.addAsyncCleanup(self._cleanup)

    async def _cleanup(self) -> None:
        os.environ['PATH'] = self.original_path
        self.temp.cleanup()

    async def test_installed_cli_is_not_run_when_not_allowlisted(self) -> None:
        runner = _Runner()
        discovery = CodexCliDiscovery(runner=runner, permitted=lambda _path: False)
        with patch('actionmesh.agent.ides.find_on_path', return_value=self.binary):
            report = await discovery.describe()
        self.assertEqual(report['state'], 'installed_unverified')
        self.assertTrue(report['installed'])
        self.assertFalse(report['version_known'])
        self.assertEqual(runner.arguments, [])
        self.assertFalse(report['model_invocation_performed'])

    async def test_version_help_and_auth_are_real_runner_probes_without_model_run(self) -> None:
        runner = _Runner()
        policy = CommandPolicy(allowed=(self.binary,), workspace_root=self.temp.name)
        discovery = CodexCliDiscovery(
            runner=runner,
            policy_for=lambda _path: policy,
            permitted=lambda _path: True,
        )
        with patch('actionmesh.agent.ides.find_on_path', return_value=self.binary):
            report = await discovery.describe()
            cached = await discovery.describe()
        self.assertEqual(report['state'], 'probed')
        self.assertEqual(report['version'], 'codex-cli 0.167.0-test')
        self.assertTrue(report['exec_help_verified'])
        self.assertTrue(report['read_only_sandbox_supported'])
        self.assertTrue(report['worktree_supported'])
        self.assertTrue(report['json_events_supported'])
        self.assertEqual(report['authentication_state'], 'authenticated')
        self.assertFalse(report['model_invocation_performed'])
        self.assertEqual(cached, report)
        self.assertEqual(len(runner.arguments), 3)
        self.assertNotIn('Logged in using ChatGPT', str(report))

    async def test_safe_result_view_projects_bounded_codex_metadata_only(self) -> None:
        projected = safe_result_view({
            'coding_agents': [{
                'agent': 'codex-cli', 'label': 'Codex CLI', 'installed': True,
                'state': 'probed', 'version': 'codex-cli 0.167.0-test', 'version_known': True,
                'authentication_state': 'authenticated', 'read_only_sandbox_supported': True,
                'model_invocation_performed': False, 'raw_output': 'private output',
            }],
            'stdout': 'private output',
        })
        self.assertEqual(projected['coding_agents'][0]['agent'], 'codex-cli')
        self.assertNotIn('raw_output', projected['coding_agents'][0])
        self.assertNotIn('stdout', projected)
