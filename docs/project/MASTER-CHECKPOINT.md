# Master checkpoint — resume here

Concise handoff. A new session should read this, `AGENTS.md`,
`docs/directives/MASTER-DIRECTIVE.md`, and `git log --oneline -1` — nothing else is
required to resume.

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
  resumes the parked execution.
- Configured policy: `ACTIONMESH_POLICY_FILE` loaded at startup; the authorizer
  reads the same policy the executor dispatches under.
- Managed service: `device.server.start` parks for approval, resumes to
  `success`, appears in the process registry as `proc_0001`, and
  `device.server.status` returns `verified: True`.

### Managed-service acceptance evidence (preserve; do not re-run casually)

One app instance, one registry, one disposable service, all IDs from one run:
service absent → started after approval `proc_0001` → HTTP 200 → verdict `met` →
stopped → `up: False` → verdict `violated` → real pending approval, no side effect
before approval → approved `success` → `up: True` → verdict `met`, repairs `1 of 2`
→ monitoring `state: active`.

## Added since that acceptance

All verified by the test suite. None of this has been re-run as a full live
acceptance in one app instance — see "Evidence state" below.

- **Approval binding.** A parked repair carries a durable binding — mission, digest,
  action type, parameters, actor, device, project, resource — written when it parks and
  revalidated at the dispatch boundary against the mission's row and the operation about
  to run. The decision is claimed one-shot, so two concurrent approvals cannot dispatch
  twice. Ordinary (non-recovery) approvals take the unchanged path.
- **Attempt journal.** Every recovery attempt is persisted from the reservation onward,
  with its fault and proposal id, so a crash leaves "this was being attempted" and a
  receipt can bind what a person was told.
- **Start-up grace.** `ACTIONMESH_MISSION_READINESS_S` (default 8s, `0` disables) is a
  bounded, polled wait after a dispatched repair before "not healthy yet" counts as a
  failure. The deadline is stored on the mission row so a restart mid-grace continues it.
  This closes the slow-start defect recorded below.
- **Restart reconciliation** (`actionmesh/voiceos/reconciliation.py`), run before the
  coordinator starts: parked repairs that survived are confirmed, ones whose execution
  did not are closed as interrupted, in-flight attempts are re-observed never replayed,
  and managed processes are re-adopted only on a kernel start-instant identity match.
- **Mission control API** (local operator only): list, read, cancel, pause, resume.
  Cancel closes parked actions before cancelling executions, so the stop is real.
- **Recovery receipts** (`actionmesh/core/audit/recovery_receipt.py`), issued only from
  settled attempts that have a proposal digest and an after-observation.
- **Mission reservation guard.** A reservation reads the stored mission inside its
  transaction and refuses one that is terminal, paused, blocked or expired.

## Evidence state

| Area | State |
|---|---|
| Approval binding, attempt journal, mission control, receipts | `VERIFIED_INTEGRATION` (real app + real store, `TestClient`) |
| Restart reconciliation | `VERIFIED_RESTART` (two real processes, `os._exit` writers) |
| Concurrency (lease fencing, one repair per resource, two workers) | `VERIFIED_INTEGRATION` |
| Start-up grace | `VERIFIED_UNIT` (simulated clock); not yet exercised against a real slow service |
| Managed-service recovery, end to end | `VERIFIED_LIVE` as recorded above, before this work |

The negative controls were confirmed to bite: removing the one-shot decision guard,
replacing re-observation with a shortcut, or removing the reservation's state guard each
fails the suite.

## Acceptance environment (needed to reproduce a live run)

```bash
ACTIONMESH_AGENT=1
ACTIONMESH_ALLOW_SHELL=1
ACTIONMESH_ALLOWED_COMMANDS="python3,<repo>/.venv/bin/python"
ACTIONMESH_WORKSPACE_ROOT=/tmp/am_ws          # working_directory must be inside
ACTIONMESH_POLICY_FILE=<file>                  # allow status; start is HIGH → ASK
ACTIONMESH_MISSION_INTERVAL_S=1
ACTIONMESH_MISSION_READINESS_S=8               # optional; 0 restores immediate verify
```

Permission scopes are concrete catalog entries: `device.server.control`,
`device.server.read`. `device.server.start` requires `name` **and** `command`
inline — it does not take a service id.

## Open defects / not done

- Start-up grace is unit-tested only; a live slow-binding service has not been run.
- A recovery receipt is not persisted anywhere permanent — it is computed on request
  from the returned dicts, not written to the audit chain.
- No live acceptance has yet covered: a restart in the middle of a real managed-service
  recovery, revocation of a permission after approval, and duplicate approval
  notifications arriving at two backend processes.

## Next executable requirement

**Live restart acceptance for a managed service.** A script exists at
`scripts/acceptance/restart_live.py`. It starts a real backend, registers a
disposable service, creates a mission, then kills and restarts the backend with the
kill placed in three different spots (parked / after approval / after the effect) and
confirms: the service is not started twice, the restarted process observes the
resource instead of replaying the effect, and the receipt over whatever happened
verifies. **It is running end to end but has not yet been confirmed green** — that is
the open item. Note the script starts a `POST /voiceos/missions` route (documented),
which does not itself carry authority: `grants`/`permissions` in a mission body are 403.

## Remaining (not started or partial)

CausalXRay runtime wiring, ResourceGraph population, dependency-aware recovery,
ProofLens, RealityFork apply and compensation (RF-01..11), MissionForge (MF-01..08),
native Mission Control UI (UI-*), Visual Intelligence X, Evidence Memory X, Capability
SDK, MCP/plugins, Vantage Bridge, SkillForge, adaptive routing, AgentArena runtime,
MeshLink physical devices, real model acceptance, security hardening, packaged release.

## Test commands

```bash
.venv/bin/python -m pytest tests -q --ignore=tests/e2e   # full suite, ~85s
.venv/bin/python -m pytest tests/unit/test_recovery.py tests/unit/test_coordinator.py \
  tests/unit/test_mission_store.py tests/unit/test_reconciliation.py \
  tests/unit/test_concurrency_safety.py tests/unit/test_recovery_receipt.py \
  tests/integration -q
.venv/bin/ruff check actionmesh tests && .venv/bin/mypy actionmesh
cd desktop && npm test
```

## Protected resources

`desktop/release/actionmesh-v6-8-r12/` (do not overwrite), the installed
application, user profiles and credentials. Do not install over the installed
app without explicit authorization. The repository is MIT-licensed; shell 6.8.0 and
backend 0.2.0 versions are independent, with `api_contract` the pinned pair.