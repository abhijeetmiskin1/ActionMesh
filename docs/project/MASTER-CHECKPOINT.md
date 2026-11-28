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

## Verified this session (managed-service recovery)

One app instance, one registry, one disposable service, all IDs from one run:

| Step | Result |
|---|---|
| Service absent initially | confirmed |
| Started via `device.server.start` after approval | `proc_0001`, agent-owned |
| HTTP health | real 200 |
| Coordinator verdict | `met` |
| Stopped via `device.server.stop` | `up: False` |
| Verdict | `violated` |
| Real pending approval | parked, action id recorded |
| **No side effect before approval** | service still down |
| Approved via `POST /approvals` | execution `success` |
| Service after approval | `up: True` |
| Verdict after re-observation | `met`, repairs `1 of 2` |
| Continued monitoring | `state: active` |

Approval boundary: approving after cancelling the mission now returns `409`
"the mission is cancelled, so it may not initiate this repair" and the service
is **not** started.

Three defects were found by tracing, not guessing: `target_for` still took one
argument while `propose` called it with two (and `TypeError` was swallowed as
"unresolvable"); arguments were resolved once and reused across candidates so a
start was dispatched with a status check's parameters; `reserve_repair`
returned bare `False` for four different situations and every one was reported
as "no repair attempt remained".

## Open defects

- A passed `device.server.start` resume runs verification immediately, so a
  service that starts slowly can be verified before it answers. Acceptance
  passed because the stub listens at once; a real slow service would need a
  retry or a bounded verification timeout.
- The recovery receipt (ProofRoute binding) is not yet persisted for a
  managed-service recovery.

## Next executable requirement

**RS-02/RS-03** — restart while awaiting approval and restart after
reservation, in separate real backend processes against one persistent store.
The action link added for the approval boundary is the natural place to
reconcile from.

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
