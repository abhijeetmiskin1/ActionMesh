"""Live cancellation and revocation acceptance (SF-01..07).

Three ways a person withdraws permission, each checked against a *real* backend, a
*real* managed service, and the actual side effect:

1. **Cancel the mission while its repair is parked.** The approval must then be refused
   and the service must stay down. A "cancelled" label over a service that still starts
   is the failure this whole feature exists to prevent.
2. **Revoke the consent the repair needs after approving but before dispatch.** The
   dispatch must be refused, because the effect is authorised by the consent at the
   moment it happens — not by the approval alone.
3. **Cancel a mission that has no parked repair.** It must stop being scheduled and must
   not be resumable.

Every process is disposable and this script kills only its own.
"""

from __future__ import annotations

import json
import os
import sys
import tempfile
import time

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))

from restart_live import (
    ACTOR,
    RESULTS,
    Backend,
    check,
    free_port,
    profile,
    req,
    service_up,
    stop_disposable_services,
    wait_state,
    write_service,
)


def setup(api_port: int, workspace: str, svc_port: int, *, delay_s: float = 0.0) -> str:
    """Project, service, consents and a mission that will repair with approval."""
    write_service(workspace, svc_port, delay_s=delay_s)
    status, project = req("POST", api_port, "/api/v1/projects",
                          {"name": "sf-live", "path": "proj"})
    check("project registered", status == 200, str(status))
    project_id = project.get("project_id", "")
    for scope in ("device.server.read", "device.server.control"):
        status, _ = req("POST", api_port, "/consents",
                        {"actor_id": ACTOR, "scope": scope, "max_risk": "high",
                         "reason": "acceptance: allow observe and repair"})
        check(f"consent {scope}", status == 200, str(status))
    status, _ = req("POST", api_port, f"/api/v1/projects/{project_id}/services",
                    {"name": "sf-svc", "command": "python3", "arguments": ["svc.py"],
                     "working_directory": "", "port": svc_port,
                     "health_path": "/health", "expected_status": 200})
    check("service registered", status == 200, str(status))
    status, mission = req("POST", api_port, "/voiceos/missions",
                          {"objective": "keep sf-svc healthy", "resources": ["sf-svc"],
                           "success_conditions": [{"kind": "http_service"}],
                           "recovery": "approval_required", "max_repairs": 2,
                           "project_id": project_id})
    check("mission created", status == 200, str(status))
    return mission.get("mission_id", "")


def parked_action(api_port: int, mission_id: str) -> tuple[str, str]:
    body = wait_state(api_port, mission_id, "waiting_approval", timeout_s=45)
    parked = body.get("pending_actions") or []
    action_id = parked[0] if parked else ""
    approvals = req("GET", api_port, "/approvals")[1]
    waiting = next((entry for entry in approvals if any(
        candidate.get("action_id") == action_id for candidate in entry.get("actions", [])
    )), None)
    return action_id, (waiting["execution_id"] if waiting else "")


def scenario_cancel_parked() -> None:
    work = tempfile.mkdtemp(prefix="am-sf-cancel-")
    workspace = os.path.join(work, "workspace")
    os.makedirs(workspace)
    svc_port = free_port()
    env = profile(work, workspace)
    api_port = free_port()
    backend = Backend(env, api_port)
    try:
        mission_id = setup(api_port, workspace, svc_port)
        action_id, execution_id = parked_action(api_port, mission_id)
        check("a repair is parked", bool(action_id and execution_id), action_id)
        check("service is down before the cancel", not service_up(svc_port), "")

        status, cancelled = req("POST", api_port, f"/voiceos/missions/{mission_id}/cancel")
        check("mission cancelled", status == 200 and cancelled.get("cancelled") is True,
              f"{status} {json.dumps(cancelled)[:140]}")

        status, answer = req("POST", api_port, "/approvals",
                             {"action_id": action_id, "status": "approved",
                              "execution_id": execution_id})
        check("the approval is refused after the cancel", status in {404, 409},
              f"{status} {json.dumps(answer)[:160]}")
        # Give any wrongly-dispatched effect time to appear before asserting absence.
        time.sleep(3.0)
        check("the service was never started", not service_up(svc_port), "")

        status, _resumed = req("POST", api_port, f"/voiceos/missions/{mission_id}/resume")
        check("a cancelled mission cannot be resumed", status == 409, str(status))
    finally:
        backend.stop()
        stop_disposable_services(workspace)


def scenario_revoke_after_approval() -> None:
    work = tempfile.mkdtemp(prefix="am-sf-revoke-")
    workspace = os.path.join(work, "workspace")
    os.makedirs(workspace)
    svc_port = free_port()
    env = profile(work, workspace)
    api_port = free_port()
    backend = Backend(env, api_port)
    try:
        mission_id = setup(api_port, workspace, svc_port)
        action_id, execution_id = parked_action(api_port, mission_id)
        check("a repair is parked", bool(action_id and execution_id), action_id)

        # Withdraw the control consent *after* the repair was frozen for approval. The
        # effect is authorised when it happens, so this must stop it.
        status, revoked = req(
            "DELETE", api_port, f"/consents/device.server.control?actor_id={ACTOR}"
        )
        check("the control consent was revoked", status == 200, f"{status} {json.dumps(revoked)[:120]}")

        status, answer = req("POST", api_port, "/approvals",
                             {"action_id": action_id, "status": "approved",
                              "execution_id": execution_id})
        refused = status in {403, 409} or (
            status == 200
            and str(answer.get("execution", {}).get("state")) in {"denied", "failed"}
        )
        check("the resume did not start the service", refused,
              f"{status} {json.dumps(answer)[:200]}")
        time.sleep(3.0)
        check("the service was never started after revocation", not service_up(svc_port), "")
    finally:
        backend.stop()
        stop_disposable_services(workspace)


def scenario_cancel_without_parked_repair() -> None:
    work = tempfile.mkdtemp(prefix="am-sf-plain-")
    workspace = os.path.join(work, "workspace")
    os.makedirs(workspace)
    svc_port = free_port()
    env = profile(work, workspace)
    api_port = free_port()
    backend = Backend(env, api_port)
    try:
        # A mission with no repair authority: it only ever observes.
        write_service(workspace, svc_port)
        status, project = req("POST", api_port, "/api/v1/projects",
                              {"name": "sf-plain", "path": "proj"})
        project_id = project.get("project_id", "")
        req("POST", api_port, "/consents",
            {"actor_id": ACTOR, "scope": "device.server.read", "max_risk": "high",
             "reason": "acceptance: observe only"})
        req("POST", api_port, f"/api/v1/projects/{project_id}/services",
            {"name": "sf-svc", "command": "python3", "arguments": ["svc.py"],
             "working_directory": "", "port": svc_port,
             "health_path": "/health", "expected_status": 200})
        status, mission = req("POST", api_port, "/voiceos/missions",
                              {"objective": "watch sf-svc", "resources": ["sf-svc"],
                               "success_conditions": [{"kind": "http_service"}],
                               "recovery": "observe_only", "project_id": project_id})
        mission_id = mission.get("mission_id", "")
        check("observe-only mission created", status == 200, str(status))
        # Let it observe at least once, then cancel.
        time.sleep(3.0)
        status, _cancelled = req("POST", api_port, f"/voiceos/missions/{mission_id}/cancel")
        check("observe-only mission cancelled", status == 200, str(status))
        time.sleep(3.0)
        body = req("GET", api_port, f"/voiceos/missions/{mission_id}")[1]
        check("it stays cancelled and unscheduled",
              body["mission"]["state"] == "cancelled" and body["next_observation_at"] is None,
              f"{body['mission']['state']}/{body['next_observation_at']}")
    finally:
        backend.stop()
        stop_disposable_services(workspace)


def main() -> int:
    for name, scenario in (
        ("cancel-parked", scenario_cancel_parked),
        ("revoke-after-approval", scenario_revoke_after_approval),
        ("cancel-observe-only", scenario_cancel_without_parked_repair),
    ):
        try:
            scenario()
        except Exception as exc:
            check(f"[{name}] scenario completed", False, f"{type(exc).__name__}: {exc}")
    passed = sum(1 for _, ok, _ in RESULTS if ok)
    print(f"\n{passed}/{len(RESULTS)} checks passed")
    return 0 if passed == len(RESULTS) else 1


if __name__ == "__main__":
    sys.exit(main())