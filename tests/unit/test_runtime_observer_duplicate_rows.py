"""The observer must read the live process when two rows share a service's label.

Found live in the managed-service acceptance: a restart leaves the previous process row
behind, so `device.server.status` reports two servers named `managed-svc` — one stopped,
one running. Both the observer's flatten and the provider's health lookup took the first
match, measured the dead process, and reported the live service as UNKNOWN. The mission
escalated and spent a repair on a service that was answering.
"""

from __future__ import annotations

import unittest

from actionmesh.voiceos.continuum_mission import Lifecycle, Mission, Verdict
from actionmesh.voiceos.runtime_observer import RuntimeObserver


def _mission() -> Mission:
    return Mission(
        mission_id="m1", objective="keep api up", state=Lifecycle.ACTIVE,
        resources=("api",), success_conditions=({"kind": "managed_process"},),
    )


class TestTheLiveRowIsTheResource(unittest.TestCase):
    def _observer(self, servers: list[dict]) -> RuntimeObserver:
        class Continuum:
            async def run_action(self, _probe, _action, _params):
                return type("Step", (), {
                    "execution_id": "e1", "state": "success", "verified": True,
                    "observed": {"servers": servers},
                })()

        return RuntimeObserver(
            continuum=Continuum(), registry=type("R", (), {"has": lambda _self, _n: True})(),
            resolve=lambda _m, _c, _r: ({"name": "api"}, None),
        )

    def test_a_running_row_wins_over_an_earlier_stopped_one(self) -> None:
        import asyncio

        observer = self._observer([
            {"label": "api", "process_id": "proc_0001", "state": "stopped",
             "process_state": "stopped"},
            {"label": "api", "process_id": "proc_0002", "state": "running",
             "process_state": "running"},
        ])
        result = asyncio.run(observer.observe(_mission()))
        self.assertIs(result.verdict, Verdict.MET, result.reason)

    def test_with_only_a_stopped_row_the_verdict_is_violated(self) -> None:
        import asyncio

        observer = self._observer([
            {"label": "api", "process_id": "proc_0001", "state": "stopped",
             "process_state": "stopped"},
        ])
        result = asyncio.run(observer.observe(_mission()))
        self.assertIs(result.verdict, Verdict.VIOLATED)

    def test_a_different_service_is_not_mistaken_for_this_one(self) -> None:
        import asyncio

        observer = self._observer([
            {"label": "other", "process_id": "proc_0009", "state": "running"},
        ])
        result = asyncio.run(observer.observe(_mission()))
        self.assertIs(result.verdict, Verdict.VIOLATED,
                      "a process this mission did not name is not its resource")
