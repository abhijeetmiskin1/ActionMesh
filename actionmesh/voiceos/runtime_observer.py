"""The production observer — a mission's goal read through the real capability engine.

The coordinator takes an injectable observer so its loop can be tested. This is the one
a running deployment supplies: it resolves the mission's resource, runs the registered
observation capability through the existing continuum runner (which is the same policy,
executor and verifier every other action uses), and turns the verified result into a
verdict.

Three rules it does not break:

* **It never synthesises a reading.** If the capability is not registered, the service
  is not configured, or the execution was not independently verified, the answer is
  ``UNKNOWN`` with the reason — not a guess at what the resource is probably doing.
* **It reads the verified observation, not the execution's success.** A probe that ran
  and returned success but was not verified tells us nothing about the service; the
  verdict comes from the observed fields of a verified step.
* **It reports the fault it can attribute.** A stopped managed process and an
  unreachable endpoint both make a health check fail, and CausalXRay needs to know
  which one this was — so the fault is named here, where the observation is.

Nothing here can repair anything. It observes and says what it saw.
"""

from __future__ import annotations

import re
from typing import Any

from actionmesh.voiceos.continuum_mission import Mission, Verdict
from actionmesh.voiceos.coordinator import ObservationResult

#: Which capability observes each supported contract type, and which observed field
#: carries the answer. Kept as data so adding a contract is one line rather than a
#: branch, and so a reader can see the whole supported set at once.
_OBSERVERS: dict[str, tuple[str, str]] = {
    "http_service": ("device.server.status", "http_healthy"),
    "managed_process": ("device.server.status", "process_state"),
    "file_exists": ("device.files.info", "exists"),
    "file_sha256": ("device.files.hash", "sha256"),
    "app_running": ("device.app.status_native", "running"),
}


class RuntimeObserver:
    """Observes a mission's resource through the registered capabilities.

    ``resolve`` turns a mission's resource reference into the details the capability
    needs — for a service, its registered row; for a file, nothing but the path. It is
    injected because only the API layer holds the project store, and a mission that
    names a service has already been scoped to a project.
    """

    def __init__(
        self,
        *,
        continuum: Any,
        registry: Any,
        resolve: Any,
        device_id: str = "",
    ) -> None:
        self.continuum = continuum
        self.registry = registry
        self.resolve = resolve
        self.device_id = device_id

    async def observe(self, mission: Mission) -> ObservationResult:
        """One observation of ``mission``'s resource, or why it could not be made."""
        contract = str(mission.success_conditions[0].get("kind") if mission.success_conditions else "")
        resource = mission.resources[0] if mission.resources else ""
        if not contract or not resource:
            return ObservationResult(
                Verdict.UNKNOWN,
                reason="the mission names no goal condition or resource to observe",
            )
        if contract not in _OBSERVERS:
            return ObservationResult(
                Verdict.UNKNOWN,
                reason=f"this build cannot observe a {contract!r} condition",
            )
        action_type, field = _OBSERVERS[contract]
        if not self.registry.has(action_type):
            # Being unable to look is not evidence about the resource.
            return ObservationResult(
                Verdict.UNKNOWN,
                reason=f"{action_type} is not registered on this deployment, so the "
                "condition cannot be observed",
            )
        try:
            parameters, expected = self.resolve(mission, contract, resource)
        except Exception as exc:
            return ObservationResult(
                Verdict.UNKNOWN,
                reason=f"the resource could not be resolved: {type(exc).__name__}",
            )
        if parameters is None:
            return ObservationResult(
                Verdict.UNKNOWN,
                reason=f"the mission's {contract} resource is not available to observe",
            )

        step = await self._run(action_type, parameters)
        if step is None:
            return ObservationResult(
                Verdict.UNKNOWN,
                reason=f"the {action_type} observation did not run",
            )
        if step.verified is not True:
            # Executed but not independently confirmed. That is not a reading of the
            # resource, whatever the execution reported.
            return ObservationResult(
                Verdict.UNKNOWN,
                reason=(
                    f"the {action_type} observation was not independently verified "
                    f"({step.state})"
                ),
            )
        observed = self._flatten(contract, step.observed or {}, parameters)
        fault = self._attribute(contract, observed, field)
        verdict = self._verdict(contract, observed, field, expected)
        return ObservationResult(
            verdict=verdict,
            evidence=(f"execution:{step.execution_id}",) if step.execution_id else (),
            fault=fault,
            reason="" if verdict is Verdict.MET else f"{contract} observed as not holding",
        )

    def _flatten(self, contract: str, observed: dict[str, Any],
                 parameters: dict[str, Any]) -> dict[str, Any]:
        """Lift the answer for *this* resource out of a multi-resource observation.

        ``device.server.status`` reports every managed process it knows about, as
        ``servers: [{label, http_healthy, ...}]``. Reading ``http_healthy`` from the top
        level found nothing, so a healthy managed service was reported UNKNOWN — an
        answer about the wrong level of the payload. The row is matched on the label
        the mission named, and only that row is read: a different process on the same
        port is not evidence about this one.
        """
        rows = observed.get("servers")
        if not isinstance(rows, list):
            return observed
        wanted = str(parameters.get("name") or "").lower()
        matching = [
            row for row in rows
            if isinstance(row, dict)
            and (not wanted or str(row.get("label") or "").lower() == wanted)
        ]
        if not matching:
            # The named resource is not in the report at all. That is a real answer about
            # its absence for a managed process, and the caller decides what it means.
            return {**observed, "absent": True}
        # A restart leaves the previous row behind: the same label can appear twice, one
        # stopped and one running. Taking the first match read the dead process, saw no
        # health, and reported UNKNOWN for a service that was answering — which escalated
        # the mission and spent the repair. The live row is this resource; a stopped
        # sibling is its history.
        running = [row for row in matching if str(row.get("state") or "") == "running"]
        chosen = running[0] if running else matching[0]
        return {**observed, **chosen}

    async def _run(self, action_type: str, parameters: dict[str, Any]) -> Any:
        """Execute one observation through the existing runner, or ``None``."""
        from actionmesh.voiceos.continuum import GoalContract, GoalState

        probe = GoalState(
            contract=GoalContract(description=f"Observe {action_type}"),
            device_id=self.device_id,
        )
        try:
            return await self.continuum.run_action(probe, action_type, parameters)
        except Exception:
            return None

    def _attribute(self, contract: str, observed: dict[str, Any], field: str) -> str:
        """The fault this observation can name, when it can name one.

        Only attributed when the observed value actually establishes it. A health check
        that failed says "not healthy" and stops there — which one of unreachable,
        unhealthy or wrong-response it was is not something this field can tell.
        """
        if contract == "managed_process":
            state = observed.get(field) or observed.get("state")
            if state in {"stopped", "exited", "terminated"}:
                return "process_exited"
            if state == "uncertain":
                return "process_identity_mismatch"
            return ""
        if contract == "http_service":
            if observed.get("http_healthy") is False:
                status = observed.get("status_code")
                if isinstance(status, int) and status > 0:
                    # It answered, so the endpoint was reachable; the response was not
                    # what the service contract expects.
                    return "wrong_response"
                return "service_unreachable"
            return ""
        if contract == "file_sha256":
            return "file_integrity_violation"
        return ""

    def _verdict(self, contract: str, observed: dict[str, Any], field: str, expected: Any) -> Verdict:
        """Compare the verified observation with what the mission asked for."""
        value = observed.get(field)
        if contract == "managed_process" and value is None:
            # `device.server.status` reports a managed server's lifecycle as `state`.
            # `process_state` is only present on the registered-service view. Reading
            # the registered field alone made every plain managed_process observation
            # UNKNOWN — a live, owned, running server judged "not holding". The
            # http_service path always supplied its own field, so no acceptance using
            # that contract could have caught it.
            value = observed.get("state")
        if observed.get("absent") and contract in {"managed_process", "http_service"}:
            # The service the mission names is not in the agent's own registry. For a
            # managed process that is an observable stopped state, not an unknown one:
            # the registry is authoritative about what it started.
            return Verdict.VIOLATED
        if contract == "managed_process":
            # A managed process's goal is "running"; every other lifecycle state is a
            # violation, and an unrecognised one is not evidence of either.
            if value == "running":
                return Verdict.MET
            if value in {"stopped", "exited", "terminated", "failed"}:
                return Verdict.VIOLATED
            return Verdict.UNKNOWN
        if contract == "file_sha256":
            digest = observed.get(field)
            if not isinstance(digest, str) or not re.fullmatch(r"[a-f0-9]{64}", digest):
                return Verdict.UNKNOWN
            want = expected if isinstance(expected, str) else str(expected or "")
            return Verdict.MET if digest == want else Verdict.VIOLATED
        if contract == "file_exists":
            if value is True:
                return Verdict.MET
            if value is False:
                return Verdict.VIOLATED
            return Verdict.UNKNOWN
        if type(value) is bool:
            return Verdict.MET if value is True else Verdict.VIOLATED
        return Verdict.UNKNOWN


__all__ = ["RuntimeObserver"]
