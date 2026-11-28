"""RS-02..RS-05 — restart acceptance across two real backend processes.

The unit tests prove the reconciliation logic against a store. This proves the part only
a second *process* can: that a mission abandoned mid-repair, and an approval parked
before a hard kill, survive on disk and are answered correctly by a fresh interpreter
sharing the same database file.

Each writer exits with ``os._exit`` so nothing is flushed on the way out — a clean close
would flush anything and make a broken commit look durable.
"""

from __future__ import annotations

import json
import subprocess
import sys
import tempfile
import textwrap
import unittest
from pathlib import Path

REPO = str(Path(__file__).resolve().parents[2])
PYTHON = sys.executable


def _execute(script: str) -> str:
    """Run a script and return its stdout. Used for writers that exit mid-work."""
    result = subprocess.run(
        [PYTHON, "-c", textwrap.dedent(script)], capture_output=True, text=True, cwd=REPO,
    )
    if result.returncode != 0:
        raise AssertionError(result.stderr.strip() or result.stdout.strip())
    return result.stdout


def _run(script: str) -> dict[str, object]:
    """Run a script and parse the single JSON object it prints as its last line."""
    out = _execute(script).strip()
    if not out:
        raise AssertionError(f"the script printed nothing to read back:\n{script}")
    return json.loads(out.splitlines()[-1])


class TestRestartWhileAwaitingApproval(unittest.TestCase):
    """RS-02: a parked repair is answerable by exactly one approval after a restart."""

    def test_a_parked_repair_survives_and_is_answered_once(self) -> None:
        directory = tempfile.mkdtemp(prefix="rs02-")
        path = str(Path(directory, "missions.db"))
        _execute(f"""
            import os
            from actionmesh.voiceos.continuum_mission import Lifecycle, Mission
            from actionmesh.voiceos.mission_store import MissionStore
            from actionmesh.voiceos.recovery import Proposal, RecoveryAttempt, RecoveryState
            store = MissionStore({path!r})
            mission = Mission(mission_id="m1", objective="keep api up",
                              state=Lifecycle.WAITING_APPROVAL, max_repairs=2, repairs=1)
            store.save_mission(mission, next_observation_at=900.0)
            proposal = Proposal(proposal_id="p1", mission_id="m1",
                                action_type="device.server.start",
                                parameters={{"name": "api"}}, resource="api")
            store.save_attempt(RecoveryAttempt(attempt_id="rec_1", proposal=proposal,
                                               state=RecoveryState.WAITING_APPROVAL,
                                               action_id="act_1", execution_id="exec_1"))
            store.link_action("act_1", "m1", proposal.digest, now=1.0,
                              action_type="device.server.start", parameters={{"name": "api"}})
            os._exit(0)
        """)
        payload = _run(f"""
            import json
            from actionmesh.voiceos.mission_store import MissionStore
            from actionmesh.voiceos.reconciliation import restore_parked_approvals
            store = MissionStore({path!r})
            class Engine:
                @staticmethod
                def awaiting_approval():
                    return []
            summary = restore_parked_approvals(store, Engine())
            allowed, why = store.claim_action_decision("act_1", decision="approved", now=9.0)
            mission, _due = store.get_mission("m1")
            print(json.dumps({{
                "summary": summary,
                "claim": allowed,
                "why": why,
                "binding_state": store.action_binding("act_1")["state"],
                "repairs": mission.repairs,
            }}))
            store.close()
        """)
        self.assertEqual(payload["summary"]["interrupted"], 1)
        self.assertFalse(payload["claim"], "an approval for a lost execution is not honoured")
        self.assertEqual(payload["binding_state"], "interrupted")
        self.assertEqual(payload["repairs"], 1)


class TestRestartAfterReservation(unittest.TestCase):
    """RS-03: a reserved attempt whose process died is not replayed, only re-read."""

    def test_a_reserved_attempt_is_reconciled_from_a_fresh_observation(self) -> None:
        directory = tempfile.mkdtemp(prefix="rs03-")
        path = str(Path(directory, "missions.db"))
        _execute(f"""
            import os
            from actionmesh.voiceos.continuum_mission import Lifecycle, Mission
            from actionmesh.voiceos.mission_store import MissionStore
            from actionmesh.voiceos.recovery import Proposal, RecoveryAttempt, RecoveryState
            store = MissionStore({path!r})
            mission = Mission(mission_id="m1", objective="keep api up",
                              state=Lifecycle.RECOVERING, max_repairs=2, repairs=1)
            store.save_mission(mission, next_observation_at=900.0)
            proposal = Proposal(proposal_id="p1", mission_id="m1",
                                action_type="device.server.start",
                                parameters={{"name": "api"}}, resource="api")
            store.save_attempt(RecoveryAttempt(attempt_id="rec_1", proposal=proposal,
                                               state=RecoveryState.DISPATCHING,
                                               execution_id="exec_1"))
            os._exit(0)
        """)
        payload = _run(f"""
            import asyncio, json
            from actionmesh.voiceos.coordinator import ObservationResult
            from actionmesh.voiceos.continuum_mission import Verdict
            from actionmesh.voiceos.mission_store import MissionStore
            from actionmesh.voiceos.reconciliation import reconcile_attempts
            store = MissionStore({path!r})
            calls = []
            async def observer(mission):
                calls.append(mission.mission_id)
                return ObservationResult(Verdict.VIOLATED, evidence=("execution:exec_1",))
            summary = asyncio.run(reconcile_attempts(store, observer=observer))
            attempts = store.attempts_for("m1")
            mission, _due = store.get_mission("m1")
            print(json.dumps({{
                "calls": calls,
                "state": attempts[0]["state"],
                "repairs": mission.repairs,
                "mission_state": mission.state.value,
                "summary": summary,
            }}))
            store.close()
        """)
        self.assertEqual(payload["calls"], ["m1"], "the resource was read once, not re-dispatched")
        self.assertEqual(payload["state"], "failed")
        self.assertEqual(payload["repairs"], 1, "the budget stays spent across the restart")
        self.assertEqual(payload["mission_state"], "escalated")
        self.assertEqual(payload["summary"]["failed"], 1)


class TestRestartAfterTheExternalEffect(unittest.TestCase):
    """RS-04: a repair whose effect landed is recorded recovered, not repeated."""

    def test_an_effect_that_landed_is_observed_and_accepted(self) -> None:
        directory = tempfile.mkdtemp(prefix="rs04-")
        path = str(Path(directory, "missions.db"))
        _execute(f"""
            import os
            from actionmesh.voiceos.continuum_mission import Lifecycle, Mission
            from actionmesh.voiceos.mission_store import MissionStore
            from actionmesh.voiceos.recovery import Proposal, RecoveryAttempt, RecoveryState
            store = MissionStore({path!r})
            mission = Mission(mission_id="m1", objective="keep api up",
                              state=Lifecycle.VERIFYING, max_repairs=2, repairs=1)
            store.save_mission(mission, next_observation_at=900.0)
            proposal = Proposal(proposal_id="p1", mission_id="m1",
                                action_type="device.server.start",
                                parameters={{"name": "api"}}, resource="api")
            store.save_attempt(RecoveryAttempt(attempt_id="rec_1", proposal=proposal,
                                               state=RecoveryState.VERIFYING,
                                               execution_id="exec_1"))
            os._exit(0)
        """)
        payload = _run(f"""
            import asyncio, json
            from actionmesh.voiceos.coordinator import ObservationResult
            from actionmesh.voiceos.continuum_mission import Verdict
            from actionmesh.voiceos.mission_store import MissionStore
            from actionmesh.voiceos.reconciliation import reconcile_attempts
            store = MissionStore({path!r})
            async def observer(mission):
                return ObservationResult(Verdict.MET, evidence=("execution:exec_1",))
            asyncio.run(reconcile_attempts(store, observer=observer))
            attempts = store.attempts_for("m1")
            mission, _due = store.get_mission("m1")
            print(json.dumps({{
                "state": attempts[0]["state"],
                "verdict": mission.verdict.value,
                "mission_state": mission.state.value,
            }}))
            store.close()
        """)
        self.assertEqual(payload["state"], "recovered")
        self.assertEqual(payload["verdict"], "met")
        self.assertEqual(payload["mission_state"], "active")


if __name__ == "__main__":
    unittest.main()