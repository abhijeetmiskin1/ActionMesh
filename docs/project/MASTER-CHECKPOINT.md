# Master checkpoint — resume here

Concise handoff. A new session should read this, `git log --oneline -1`, and
the requirement table in `ROADMAP.md` — nothing else is required to resume.

**Branch:** `main` · **Last verified commit:** see `git log`

## Where the work stands

Verified live (real OS, real engine, no test harness constructing anything):

- Persistent missions in SQLite; coordinator starts from the app lifespan.
- `RuntimeObserver` runs registered observation capabilities through
  `continuum.run_action`; a real Calculator mission observed `MET` running and
  `VIOLATED` after quitting.
- Autonomous preauthorized recovery: proposed `device.app.launch_native`,
  dispatched through the engine, re-observed, verdict `MET`, attempt consumed.
- Approval parking: `ASK` creates a real pending approval; `POST /approvals`
  resumes the parked execution (observed `graph_3d565d146395` /
  `act_6487ad1ba119` → `success`).
- Configured policy: `ACTIONMESH_POLICY_FILE` loaded at startup; the authorizer
  now reads the same policy the executor dispatches under.
- Managed service: `device.server.start` parks for approval, resumes to
  `success`, the service appears in the process registry as `proc_0001`, and
  `device.server.status` returns `verified: True`.

## Acceptance environment (needed to reproduce)

A managed service needs **all** of these, each a real boundary, not a bug:

```bash
ACTIONMESH_AGENT=1
ACTIONMESH_ALLOW_SHELL=1
ACTIONMESH_ALLOWED_COMMANDS="python3,<repo>/.venv/bin/python"
ACTIONMESH_WORKSPACE_ROOT=/tmp/am_ws          # working_directory must be inside
ACTIONMESH_POLICY_FILE=<file>                  # allow status; start is HIGH → ASK
ACTIONMESH_MISSION_INTERVAL_S=1
```

Permission scopes are concrete catalog entries: `device.server.control`,
`device.server.read`. `device.server.start` requires `name` **and** `command`
inline — it does not take a service id.

## Open defects

1. **`RuntimeObserver._verdict` reads the wrong level for `http_service`.**
   `device.server.status` returns `{servers: [{label, http_healthy, ...}]}` but
   the observer reads `observed.get("http_healthy")` at the top level, so a
   healthy managed service reports `UNKNOWN`. Needs to read the matching row.
2. Managed-service mission has not yet completed the full
   healthy → violate → approve → recover → verify cycle end to end.

## Next executable requirement

**AP-11** — the controlled managed-service approval-required recovery
acceptance, after fixing defect 1. Evidence to capture: mission id, proposal
digest, approval id, execution id, before/after observation, repair budget,
receipt, subsequent scheduler observation.

## Remaining (not started or partial)

Restart during recovery (RS-03), concurrent ownership (RS-07/08),
cancellation and revocation acceptance (SF-01..07), recovery receipts (PR-01),
CausalXRay runtime wiring, ResourceGraph population, RealityFork apply and
compensation (RF-01..10), MissionForge (MF-01..08), native Mission Control
(UI-*), real model acceptance, MeshLink physical devices, packaged release.

## Test commands

```bash
.venv/bin/python -m pytest tests/unit/test_recovery.py tests/unit/test_coordinator.py \
  tests/unit/test_mission_store.py tests/security -q
.venv/bin/ruff check actionmesh tests && .venv/bin/mypy actionmesh
cd desktop && npm test
```

## Protected resources

`desktop/release/actionmesh-v6-8-r12/` (do not overwrite), the installed
application, user profiles and credentials. Do not install over the installed
app without explicit authorization.
