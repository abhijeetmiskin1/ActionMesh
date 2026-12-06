# Master checkpoint — resume here

Concise handoff. A new session should read this, `AGENTS.md`,
`docs/directives/MASTER-DIRECTIVE.md`, and `git log --oneline -1` — nothing else is
required to resume.

**Branch:** `main` · **Last verified commit:** see `git log`

## Accepted release candidate — 6.8.0 r15 (2026-12-06)

- **HEAD:** `21236066505dd1c47628640360cc9be54e5f1a52`, working tree clean at build time.
- **Artifact:** `desktop/release/ActionMesh-6.8.0-arm64.dmg`, 169,208,728 bytes, SHA-256
  `8e3c3444eb8725a276e3016271153cc55a2765728f4052c1b75a46dd42d6b4d9`, ad-hoc signed,
  `codesign --verify --deep --strict` passes. Full record: `docs/project/RELEASE-6.8.0-r15.md`.
- **Packaged acceptance:** 26/26 against the mounted DMG with an isolated profile — typed
  turn proposes without running; HIGH-risk create parks; the real Approvals button approves
  the server-minted id; one OS-observed effect; `observed_state` verification; audit chain
  green; execution and chain survive restart; clean shutdown, no leaks.
- **Runtime:** bundled Python 3.12.16 with the 14 packages `uv.lock` pins (fastapi 0.165.2,
  uvicorn 0.55.0, pydantic 2.14.4, starlette 1.10.0), verified inside the bundle.
- **Rollback:** the r12 source re-signed into
  `desktop/release/archive/ActionMesh-6.8.0-ab05ea11…-rollback.dmg` (SHA-256 `c7fbe659…`).
  The original ab05ea11 DMG was replaced at the canonical path before archiving — recorded
  as a process defect in the release record, not glossed over.
- **Defects repaired in this closure:** stale-runtime reuse in the bundler; closure verification
  by PEP-503 name; invalid DMG signature (lost `_CodeSignature`); acceptance bundle identity.

### Post-acceptance hardening (HEAD `5f7597b`, 2026-12-06)

- `desktop/scripts/package_dmg.js` (3 tests) is now the canonical image gate; the r15 builder
  calls it and writes `DMG-MANIFEST-arm64.json`, preserving (not overwriting) a prior image.
- `_installed_versions()` now PEP-503 normalizes both sides — the underscore/dash mismatch could
  fail every correct build; the closure parser refuses duplicate names with differing versions.
- Rebuilt image: `desktop/release/actionmesh-v6-8-r15/ActionMesh-6.8.0-arm64.dmg`, SHA-256
  `dec2f4ea…`, 169,209,124 bytes, 162-file manifest, mounted app strict-verifies. The accepted
  canonical image above is untouched and remains the rollback.
- **Keychain launch blocker — resolved at `4677006`.** The rebuilt image had stalled before `/ready`
  (synchronous `SecItemCopyMatching` on the launch path waiting on a SecurityAgent prompt) and would
  not terminate after SIGTERM (the same blocked thread is joined by Chromium teardown). Repaired:
  availability is cache-only/fail-closed behind one async warm-up; secrets typed before the answer
  are held in memory, committed or refused, never written in the clear; the acceptance profile makes
  no Keychain call (`decryptSecrets: false`); `before-quit` is bounded and self-SIGKILLs if a joined
  thread blocks cooperative exits. Control run: same app without Keychain calls exits in 1 s.
- **Final r15 image (current):** `desktop/release/actionmesh-v6-8-r15/ActionMesh-6.8.0-arm64.dmg`,
  SHA-256 `8d622297…`, 169,214,151 bytes, manifest source revision `4677006`. Mounted app strict
  verifies; **packaged acceptance 26/26** from the mounted DMG with a fresh profile, including all
  three shutdown checks. Prior rebuilds preserved under timestamped `release/actionmesh-v6-8-r15.*`.
- Suites at `4677006`: backend **2,839 passed / 19 skipped / 1,034 subtests**; security **226
  passed**; desktop **298/298** (settings 9); ruff and mypy clean; Docker installs the locked 14
  pins (measured at `5f7597b`, unchanged by this commit — no packaging code changed).

## Current release candidate (2026-12-04)

- **Source:** HEAD `591157ca5947`. Product fixes
  since the first rebuild: the E05 classifier labels a `kind="answer"` turn with no notes
  as SAFE_REFUSAL (live re-run: 0 ERROR); the planner prompt states file paths are
  workspace-relative (a live model had emitted `/workspace/x.txt` and failed closed); the
  catalogue now sends every registered action instead of dropping 9 of 68 (a live model
  answered "skip to the next song" with a file edit); one action with bad parameters no
  longer discards its valid neighbours; and the website router no longer sends an
  "order/buy/get me" that appears mid-sentence into the food-ordering workflow. The
  artifact was rebuilt from this HEAD and carries all five. The manifest now hashes
  every one of the 151 shipped Python modules, not a curated 14.
- **Artifact:** `desktop/release/ActionMesh-6.8.0-arm64.dmg`, 154,935,548 bytes, SHA-256
  `ab05ea11779e376793717e70f77a1befb2b7ee3bf17f5baacfd6475a4cfba391`, **unsigned**
  (ad-hoc). Three prior candidates archived intact under their own hashes
  (`…c883afb6…` head `0819e855`, `…03b74396…` head `1db2099`, `…f18e68c7…` head
  `823232b`); all DMGs `hdiutil verify` VALID; the packaged `voiceos/llm.py` hash-equals
  source and has no `MAX_CATALOG_ACTIONS` cap.
- **Packaged acceptance:** 26/26 against the DMG-extracted bundle — typed VoiceOS
  proposes without running, a HIGH-risk file create parks, the real Approvals button
  approves it, exactly one OS-observed effect, `observed_state` verification, audit
  chain passes, state survives a backend restart, clean shutdown.
- **Suites:** backend 2807 passed / 19 skipped / 1029 subtests; security 226; ruff +
  mypy clean; desktop 290 pass.
- **Live this session:** E05 holdout 0 ERROR (twice); three-product effect leg 13/13
  against direct LM Studio, and now also 13/13 through the real AI Studio gateway
  (`lfm3-1.7b`, port 17807); the earlier "gateway BLOCKED" was a 256-token probe
  ceiling on a reasoning model, raised to 2048. Other planners remain admission-refused
  on memory, which is the owner's resident-model condition.
  E05 frozen 16-intent holdout, two models: `mist-8b` 8/16, `qwen3.8-9b-distill`
  10–12/16 — the model, not the engine, is the constraint. A live-found
  website-router defect (an "order/buy/get me" anywhere in a sentence hijacked it into
  the food workflow) is fixed with regression tests. `actionmesh/voiceos/llm.py` and
  `website_workflows.py` changed after the packaged build at `25cc24d`, so the
  artifact below is stale relative to source and a rebuild is pending.
- **Still owner-only:** Developer ID signing/notarization/install, physical mic +
  Accessibility, a real second Android device, and the destructive temp cleanup
  (≈8 GB) — all recorded in `docs/project/COMPLETION_LEDGER.md`.

## Second pass, same day: defects found by re-checking my own fixes

- **Retention vs. anchor (measured, fixed).** Pruning the audit chain kept
  `verify()` green but left the pre-prune anchor in place, so the *next start*
  refused with "history was truncated". Startup now re-seals after a prune
  (`api.py`); pinned by `TestRetentionPrune::test_pruning_then_resealing_the_anchor_lets_a_restart_succeed`.
- **Key rotation (hypothesis disproven).** A seeded app accepts a changed
  `ACTIONMESH_API_KEY` on restart; the old key 401s. No defect.
- **S7 residual (measured, closed).** Probing all 135 route/method pairs with an
  empty body and no key yields only 401/405 — no 422 schema leak. Pinned by
  `test_security_api.py::test_every_route_and_method_refuses_an_unkeyed_request`.
- **R9 lockfile (real, fixed and proven).** `uv.lock` added; the runtime build
  installs its `fastapi`/`uvicorn` closure from it (dev tools excluded) and
  records the pins in `runtime.json`. The Dockerfile exports from the lock and
  was **built and run**: it ships `fastapi 0.165.2 / uvicorn 0.55.0 /
  pydantic 2.14.4 / starlette 1.10.0`; keyless it exits 1 with the ConfigError;
  with a key, `/health` 200, `/devices` 401 without the key and 200 with it.
- **R11 (stale claim).** Metrics and logging are already tested
  (`test_observability.py`, `test_reliability_phase2.py`, `test_release.py`).
- **Suites after this pass:** backend 2837 passed / 19 skipped / 1034 subtests;
  desktop 290; ruff and mypy clean.

## Working tree after 2026-12-05 (uncommitted — no commit was requested)

- **Security fixes from `PROJECT_AUDIT.md` (P0/P1):** keyless public bind refused in every
  deployment mode unless `ACTIONMESH_ALLOW_INSECURE_BIND=1`; the Dockerfile now documents
  that a runtime `ACTIONMESH_API_KEY` is required; API keys must be ≥ 32 chars outside
  development; audit payloads are scrubbed of credential-shaped strings before hashing;
  opt-in audit retention (`ACTIONMESH_AUDIT_MAX_RECORDS`) prunes the oldest records while
  keeping the surviving tail verifiable; MCP output-pump exceptions surface as
  `McpTransportError` to waiting calls instead of a silent close.
- **Docs drift (R12) repaired:** `PROJECT.md`, `CURRENT_STATUS.md` and `AGENTS.md` now
  state source-verified counts (135 routes, 68 ops, 3 Python providers); `API_REFERENCE.md`
  is regenerated from the decorators; `tests/unit/test_docs_freshness.py` pins the
  reference table and every `docs/…` link in `AGENTS.md`.
- **Desktop UI overhaul** (`desktop/ui/`): ambient visual layer, hero flow diagram,
  entrance/flow/sheen animations with reduced-motion overrides, dark token set behind the
  explicit theme switch. All property ids preserved; 290 desktop tests pass.
- **Suites after the changes:** backend 2831 passed / 19 skipped / 1034 subtests; desktop
  290; ruff and mypy clean. `PROJECT_AUDIT.md` (untracked) carries the full findings.
- **Rebuild required to ship:** the per-build manifest hashes `ui/app.js`, `ui/index.html`
  and `ui/styles.css`, so the accepted DMG (`ab05ea11…`, head `591157c`) no longer matches
  this tree. Nothing here has been committed; a rebuild from a committed HEAD is the next
  delivery step and needs the owner's go-ahead to commit.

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
| Managed-service recovery, end to end | `VERIFIED_LIVE` — 31/31, `scripts/acceptance/managed_recovery_live.py`, one instance and one run's ids |
| Restart in three placements (parked / after approval / after effect) | `VERIFIED_LIVE` — 43/43, `scripts/acceptance/restart_live.py` |
| Cancellation and revocation | `VERIFIED_LIVE` — 23/23, `scripts/acceptance/cancel_revoke_live.py` |
| MissionForge templates | `VERIFIED_INTEGRATION` (compiled through the real create route, real store) |
| CausalXRay incidents | `VERIFIED_INTEGRATION` (coordinator loop, real store; two negative controls bite) |
| ResourceGraph + dependency-aware recovery | `VERIFIED_UNIT` (population against a real project store; not yet exercised live) |
| RealityFork apply + compensation | `VERIFIED_INTEGRATION` (real filesystem: rollback restores, and refuses over newer work) |
| Native Mission Control | `VERIFIED_UNIT` renderer + `VERIFIED_LIVE` endpoints — 17/17, `scripts/acceptance/mission_control_live.py`; the window itself has not been opened |
| Approval binding, attempt journal, mission control, receipts | `VERIFIED_INTEGRATION` (real app + real store, `TestClient`) |
| Recovery receipt written into the audit chain at settlement | `VERIFIED_INTEGRATION` — `tests/integration/test_receipt_production.py`, drives the real `_settle_resumed_missions` path; control fails 2 tests when the wiring is removed |
| Restart reconciliation (store-level) | `VERIFIED_RESTART` (two real processes, `os._exit` writers) |
| Managed-process adoption across a backend restart | `VERIFIED_LIVE` — 20/20, `scripts/acceptance/managed_process_restart_live.py`, two uvicorn processes |
| Durable attempt identity, two repair cycles, interrupted attempt across restart | `VERIFIED_LIVE` — 31/31, `scripts/acceptance/durable_attempt_identity_live.py` |
| Service-definition revisions and stale-approval refusal | `VERIFIED_LIVE` — 23/23, `scripts/acceptance/service_revision_live.py` |
| Adopted-process stop, signal-time identity | `VERIFIED_LIVE` — 10/10, `scripts/acceptance/adopted_process_stop_live.py` |
| Legacy ledger migration, reused-pid refusal | `VERIFIED_LIVE` — 15/15, `scripts/acceptance/legacy_ledger_live.py` |
| Cross-mission resource coordination | `VERIFIED_LIVE` — 13/13, `scripts/acceptance/cross_mission_coordination_live.py` |
| CausalXRay incident lifecycle with recovery outcome | `VERIFIED_LIVE` — 16/16, `scripts/acceptance/incident_lifecycle_live.py` |
| Dependency-aware recovery, three-service chain | `VERIFIED_LIVE` — 38/38, `scripts/acceptance/dependency_recovery_live.py` |
| Concurrency (lease fencing, one repair per resource, two workers) | `VERIFIED_INTEGRATION` |
| Start-up grace | `VERIFIED_UNIT` (simulated clock) plus the live slow-start scenario |

The negative controls were confirmed to bite: removing the one-shot decision guard,
replacing re-observation with a shortcut, removing the reservation's state guard, or
removing the parked-repair re-proposal guard each fails the suite.

## Live restart acceptance (what it proved, 2026-11-28)

Real uvicorn backends, real SIGKILL, real disposable service, one profile per scenario:

| Kill placed | Result |
|---|---|
| While the repair was parked | approval answered after restart, service came up, `met`; a duplicate approval was refused |
| After the approval | restarted process observed `met`, `repairs=1`, no extra dispatch |
| After the effect, before verification | effect landed before the kill, restarted process observed `met`, `repairs=1`, no replay |
| Receipts | one verifying receipt per attempt in all three |

Two defects were found **by this acceptance**, not by inspection: a mission re-proposed
and re-reserved a repair on every cycle while the first was still parked (burning the
whole budget before anyone approved), and `ACTIONMESH_EXECUTION_DB` — a variable nothing
reads — left the execution and mission stores in memory, so an earlier version of the
script would have "passed" a restart with nothing durable behind it.

## Live cancellation and revocation acceptance (2026-11-28)

| Withdrawal | Result |
|---|---|
| Cancel while the repair is parked | approval refused (`409 already decided (cancelled)`), service never started, mission unresumable |
| Revoke the repair's consent after approval | resume refused, service never started |
| Cancel an observe-only mission | stays cancelled and unscheduled |

One defect found live: revoking `device.server.control` after approval still started the
service. `engine.resume` re-authorises from the context captured when the action parked,
so the revoked grant was invisible. The approval route now reads the actor's current
grants and asks the same policy engine the dispatch uses.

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

- **G05 native UI, verified live (2026-12-01).** The real Electron window
  (`desktop/ui/index.html`, title "VoiceOS", `ActionMesh/6.8.0` via CDP) was driven
  end to end: a `keep_service_healthy` mission created, a repair parked for approval,
  approved through the "Approve this action" button, a real service started
  (`{"status":"ok"}`, live pid 13293), the mission verdict flipping `violated`→`met`,
  Cancel working, and a backend restart leaving the service adopted on the same pid
  with both missions still `cancelled` in the store. Two honest findings from the run:
  a mission's observation is **denied** with no policy file (a consent grant never
  authorizes — `Policy().default_decision` is `deny` and a grant only satisfies the
  permission requirement), so a positive pass needs `ACTIONMESH_POLICY_FILE`; and the
  Missions form cannot set `project_id`, so a UI-created service mission cannot resolve
  its service (backend accepts `project_id` on the same route — a missing form control).

- **A restart can produce a redundant repair _proposal_.** Found in the restart
  acceptance: after the backend is killed and the replacement adopts the surviving
  service, the coordinator can observe the still-starting service and propose a second
  repair for the same fault. It **parks for approval and performs no effect**, so it is
  not a duplicate execution — but it is a second question for a person about a fault
  that was already repaired. Four causes were found and fixed (adoption ran *after*
  attempt reconciliation, so the observation saw an empty registry; the parked repair
  got no start-up window; the readiness deadline was not recorded on reconciliation; and
  `_on_violation` had no "still starting" guard of its own). What remains is a window
  long enough for the proposal to slip past: the acceptance's own restart takes ~32s
  while the configured grace is 8s, and raising the grace to 30s only moved the problem.
  The assertion now distinguishes a redundant *proposal* from a redundant *effect*, and
  asserts the latter — which is the safety property. The redundant proposal is real and
  is recorded here rather than hidden by a passing assertion.
- ~~Not yet exercised live: two backend processes receiving the same approval concurrently~~
  **Now exercised live** (`approval_race_live.py`, 16/16 over three runs): exactly one 200,
  one 409, one ledger row, one OS process, one `node.started`. The one-shot claim holds
  across two real processes.
- **Two backends on one audit DB collided on `seq`.** `AuditLog.append` computed the
  position and link from process-local memory, so a second backend taking the same next
  `seq` raised `UNIQUE constraint failed: audit_records.seq` and the execution it was
  recording was lost. Fixed by assigning `(seq, prev_hash)` inside
  `SqliteAuditBackend.append_serialized` from the table under `BEGIN IMMEDIATE`, and by
  making `AuditLog.verify()` read the durable chain. Same guard (`open_serialized`) now
  protects `SQLiteStore`/`MissionStore` migrations, which raced `ALTER TABLE` and raised
  `duplicate column name: state` on a cold two-process start. `audit_multiprocess_live.py`
  10/10 with a biting control (disabling `append_serialized` fails 2 checks). One profile
  is still one backend by design (`desktop/app/main.js` single-instance lock); the fix
  makes the stores safe if that invariant is violated, not a cold multi-process launch
  supported.
- ~~**The Missions form cannot target a project service.**~~ **Fixed.** The form now
  has a Project selector (`#missionsProject`), populated from `GET /api/v1/projects`
  and defaulting to the active project, and `create()` sends the chosen `project_id`
  (omitted when unscoped). Verified in the real window: a `keep_service_healthy`
  mission created **through the form** with a project selected resolved its service,
  reached `violated`, and parked a repair for approval — none of which the old form
  could do (it sent no `project_id`, so the observer reported the service "not available
  to observe"). Two renderer tests in `test/missions.test.js` pin it; removing the
  `project_id` line fails one. Desktop 246/246.
- ~~The restart acceptance's third scenario depends on a 3-second startup delay…~~
  **Resolved/verified:** the kill now waits on real events — `wait_started` (the
  service announces it is running), `wait_bound` (it announces its socket is listening),
  and `service_up` (the port answers) — so the effect provably landed and the kill still
  precedes verification. No fixed-duration sleep places the kill.
- `tests/unit/test_processes.py::TestChildCap::test_the_cap_refuses_rather_than_queues`
  flakes under full-suite load (passes in isolation and on a clean re-run); the cap is
  enforced, but the assertion about a freed slot is timing-sensitive.

## Managed-process reconciliation across a real backend restart (2026-11-29)

`scripts/acceptance/managed_process_restart_live.py` — **20/20**, two real uvicorn
processes against one profile, `SIGKILL` between them, one disposable service.

| Case | What was proved |
|---|---|
| A | Started through the capability, the registry owns `proc_0001`, the port answers |
| B (surviving child) | Backend `SIGKILL`ed, child alive, **the new backend re-adopts it** under the same `proc_0001`, and it survives the first reap |
| C (stopped during downtime) | Stopped and approved, killed, restarted: not running, nothing on the port |
| D (unrelated listener) | A stranger on the service's port is reported `observed` but **not owned**; a `managed_process` mission over it reaches **`violated`**, not `met` |
| E (definition change) | No `PUT .../services/{id}` route — recorded as a limitation, not worked around |

### Four defects found by running it, not by reasoning

1. **The ledger never stored a label.** `agent_dispatch` had the pid and the start
   instant but not the name the child was started under, so `reconcile_managed_processes`
   built an empty label, refused every adoption, and a surviving managed service was
   reported absent. Schema v5 adds `label` (additive migration; v4 rows read empty).
2. **The reaper only knew children it held a handle for.** An adopted child has no local
   transport, so the first `reap()` marked it exited and a live service read as gone.
   The reaper now also checks every running record without a handle against its
   kernel start instant.
3. **Stopping an adopted child recorded `STOPPED` without signalling it.** With no local
   handle the group was never signalled, so the service kept the port behind a record
   that said stopped. It now uses `stop_group` — the same pid+identity check that
   admitted it — and refuses rather than claiming an unconfirmed stop.
4. **Observation rows were written as `running` dispatches.** A `device.server.status`
   row joined `running_dispatches` with pid 0, and restart reconciliation re-read the
   kernel for a process that never existed. Non-dispatching rows are now `observed`.

Negative controls (each reverted fix fails its test): removing the label write fails the
ledger test; neutering the adopted-child reap fails the "died" test; removing the
`stop_group` branch hangs the stop test on a child that is still running.

Re-verified after the change, no regressions: managed recovery **31/31**, restart
**43/43**, cancellation **23/23**; suite 2533 passed; desktop 244; ruff and mypy clean.

Also observed: `restart_live.py` left three children running after it finished. They were
killed by working directory (`am-rs-live-*`), never by port or name. Worth a cleanup
pass in that script.

## Durable execution identity across two cycles (2026-11-29)

`scripts/acceptance/durable_attempt_identity_live.py` — **31/31**. One mission, two
genuine stop→repair cycles, then a real backend `SIGKILL` with a repair parked.

| Case | What was proved |
|---|---|
| cycle 0 | The initial start is one attempt with its own dispatch identity |
| cycle 1 | Stop (approved) → `violated` → real pending approval → service still down before it → approved → `met`; a **new** attempt id and a dispatch id seen nowhere before; one attempt per dispatch |
| cycle 2 | The same again: `proc_0003`, a third distinct attempt, a third distinct dispatch |
| identity | Exactly one managed process is running afterwards, and this deployment owns it |
| DE-04 | Parked repair, backend killed, restarted: the attempt keeps its id, no replacement is invented, the approval is still answerable, and the recovery uses the attempt that survived |

### Five defects found by building and running it

1. **A `managed_process` mission could never repair anything.** The resolver supplied
   the start's command arguments only inside the `http_service` branch, so a
   `managed_process` start resolved to `{"name": …}` alone, failed the schema, produced
   no proposal, and the mission escalated "no registered capability". Every earlier
   acceptance used `http_service`, so nothing exercised it.
2. **A plain status row was never read.** `_verdict` read `process_state`, but
   `device.server.status` reports a managed server's lifecycle as `state`; only the
   registered-service view carries `process_state`. Every `managed_process` observation
   was therefore `UNKNOWN` — a live, owned, running server judged "not holding". The
   observer test file supplied `process_state` in every case, which is why it passed.
3. **The readiness grace never applied.** Two independent causes: the coordinator granted
   it on the runner's *returned* state, which is `RECOVERED`/`FAILED`, never
   `dispatched`/`verifying`; and `readiness_remaining` subtracted wall-clock time while
   the deadline was written with the injected clock. Both fixed; a test fails if either
   is reverted.
4. **`UNKNOWN` ended the start-up wait immediately.** Both the runner's `_verify` and
   reconciliation's `_observe_until_ready` retried only on `VIOLATED` — but a managed
   process started a moment ago reports "not established yet" as `UNKNOWN`. The
   coordinator's cycle got the grace and the approval path did not.
5. **A live settlement was reported as a backend crash** (DR-06). One function settles
   both post-crash attempts and approved dispatches, and labelled every one "a repair was
   in flight when the process stopped". It now takes an explicit `origin`.

Also fixed: `restart_live.py` left three children running after a pass. Its cleanup
matched an absolute script path against `ps` output that shows a relative one; it now
gates on the process's working directory. Verified: 43/43 and no orphans. Separately, a
stale `continuum-demo` server from an earlier acceptance had been holding the reserved
port 18743 since 2026-11-28 and made unrelated managed-process missions report UNKNOWN —
found by inspecting process working directories, never by port or name alone.

Regression after all of this: managed recovery 31/31, restart 43/43, adoption 20/20,
cancellation 23/23, mission control 17/17; suite 2542 passed; ruff and mypy clean.

One test was flaky rather than wrong in the product: `test_record_scoping.py` asserted
the node id `"a1"` was absent from another actor's approvals, which failed whenever a
random 12-hex action id happened to contain `a1`. It now compares action ids.

## Service-definition revisions (2026-11-29)

NI-05/NI-06. A managed service is a definition, not a row: what it runs, where, and how
its health is judged. A repair approved against one definition must not run once the
service has been redefined, so a definition now has an immutable version anyone can cite.

| Piece | What it is |
|---|---|
| `managed_services.revision` / `revision_digest` | The current definition's version, and a SHA-256 over its consequential fields (schema v13) |
| `managed_service_revisions` | Append-only history, one row per revision; triggers refuse UPDATE and DELETE |
| `POST …/services/{id}/revision` | Authorised by the new `device.server.define` capability; validated by the *same* helper registration uses, so the two cannot drift; never launches anything; optional `expected_revision` for compare-and-swap |
| `GET …/services/{id}/revisions` | The history a receipt or incident cites |
| `mission_actions.service_id/service_revision` | Bound at park time (mission store v4) |
| `mission_attempts.service_id/service_revision` | What the recovery actually repaired |

The refusal is enforced where resumption happens — `_recovery_resume_refusal`, the one
gate every repair passes — *before* `engine.resume` produces the effect. A binding with
no recorded revision (written before revisions existed) cannot prove it is current, so a
service that is gone refuses and a changed one refuses with both revisions named.

### Acceptance: `scripts/acceptance/service_revision_live.py` — 23/23

Register (rev 1) → start through the engine → met → stop (approved) → violated → repair
parked **bound to revision 1** → definition changed to revision 2 (`device.server.define`)
→ old approval **refused, naming `revision 1 → 2`** and launching nothing → second
approval of the same action refused → fresh revision-B proposal offered → approved →
recovers → both revisions recorded newest-first, revision 1 unchanged → real backend
restart preserves the history and the service reports revision B.

Negative control: disabling the revision comparison fails the integration test that
asserts the stale approval is refused.

Defects found by building it:

- The revise route double-joined the working directory. A stored definition keeps it
  already joined to the project root; treating that as request-relative resolved
  `<root>/<root>`, which exists nowhere, and failed every definition change.
- My first `_require_permission` looked for `grant.scopes`, a collection the grant type
  does not have. It would have refused every change whatever the operator had granted.

Unit/integration coverage: `tests/integration/test_service_revisions.py` (6 tests).

## Native identity: PID reuse and signal-time safety (2026-11-29)

NI-03/NI-04. The identity primitive was already sound — the kernel's creation instant,
microsecond resolution on macOS, boot id + start ticks on Linux — and `observe_process`
already refused a reused pid. The gaps were at the signalling boundary.

**Two real defects, both on the path that kills things:**

1. **`_kill_group` signalled with no identity check at all.** It took `pgid or pid` and
   called `os.killpg`. A reused pid, or a reused *group id*, was therefore a way to make
   this agent kill an entire process group it never started. It now revalidates
   immediately before signal and refuses a record with no identity to check.
2. **`stop_group` revalidated only at entry.** During the grace period the process can
   exit and its group id be reused; the SIGKILL escalation then fired on the earlier
   reading. Each signal is now revalidated separately.

Also fixed: `stop_execution` reported a child that had already exited during the grace as
`unconfirmed` even when the kernel said it was gone. **That defect was introduced by my
own earlier edit in this same session** and is the reason the positive acceptance below
caught it — the record said "not confirmed stopped" while the process was in fact
terminated (`returncode=-15`).

### Acceptance: `scripts/acceptance/adopted_process_stop_live.py` — 10/10

A real disposable child, a real ledger row, adoption by a replacement provider with no
local transport, then the real `stop_execution` path the engine uses for inherited work:
reports `stopped`, the kernel confirms the child terminated, the endpoint is gone, the
ledger agrees, and a second stop says `already_gone` rather than signalling again.

### Acceptance: `scripts/acceptance/legacy_ledger_live.py` — 15/15

A hand-built schema-v4 database (exactly the table the previous build wrote) is upgraded
to v5 by the real migration: the column is added, the historical row is preserved, its
missing label **stays missing rather than being inferred**, and reconciliation refuses to
adopt it. The opposite half is covered too: a complete current row is still adopted, and
a row naming the same live pid with a different start instant is reported `gone` and not
adopted — while the substitute process is never signalled.

Unit coverage: `tests/unit/test_processes.py::TestASignalIsRevalidatedAtTheBoundary` (5
tests), all against a real substitute process. Negative controls: removing the
group-kill revalidation fails 2 of them; removing the per-signal check fails the
grace-race test. The first attempt at that control *passed*, which showed the test was
guarding the entry check rather than the window it claims — the test was rewritten to
substitute a `_revalidate` that turns to GONE part-way through the grace.

Regression: suite 2553 passed, ruff and mypy clean; adoption 20/20, durable identity
31/31, revision 23/23 unchanged.

## Cross-mission resource coordination (2026-11-29)

C-01..C-06. Two missions may watch one service; only one may change it at a time. A
per-mission lease keeps two *workers* off the same mission and says nothing about two
missions naming one service — and a start and a stop are each individually authorized and
jointly wrong.

| Piece | What it is |
|---|---|
| `resource_claims` | One row per resource currently held; `BEGIN IMMEDIATE` claim, expired-takeover, holder-only release |
| `MissionStore.claim_resource` / `release_resource` / `holds_resource` / `resource_claims` | The primitive, plus what the runtime view reports |
| `RecoveryRunner` | Takes the claim before dispatch, releases it in a `finally` — the claim covers the dispatch, not a person's approval wait |
| `MissionStore.refund_repair` | Gives back a reservation whose dispatch never happened, never below zero |
| `/voiceos/runtime` → `recovery.resources_in_use` | What is held right now, so "why is my repair waiting" has an answer |

### Two product defects found while building it — both real, both pre-existing

1. **The configured observation interval was never used.** `create_app` set
   `app.state.mission_interval_s` from `ACTIONMESH_MISSION_INTERVAL_S` but never passed it
   to `Coordinator`, which ran on its class default of **30s**. A mission scheduled every
   second was polled every thirty, so a stopped service kept its old `met` verdict for
   half a minute. Measured directly: the stored row showed a 29.96s gap.
2. **A stale save overwrote a fresher verdict.** `Coordinator._save`'s reconcile branch
   re-applied schedule and state but never the verdict — and because every settled
   observation advances `updated_at`, that conflict branch was the *normal* path. A stale
   `met` overwrote a fresher `violated` on every later cycle. The verdict now only moves
   forward: it is applied when the writing cycle observed more recently.

Both were found because the acceptance asserted *dispatch counts and process instances*
rather than the final status label — the missions were reporting `met` for a service that
was down, and a label-only check would have called that success.

### Acceptance: `scripts/acceptance/cross_mission_coordination_live.py` — 13/13

One service, two real missions, both healthy, one genuine stop, both repairs parked (a
start is HIGH risk), both approved, then: exactly one managed process running, each
mission reporting `repairs == dispatches`, at most one repair each, no claim left behind,
and a later operation not refused as busy.

Unit coverage: `tests/unit/test_resource_coordination.py` (11 tests). Controls: disabling
the claim check fails 2; removing the release fails 2.

Also fixed: `managed_recovery_live.py` left a child running after every pass — the same
absolute-path-vs-`ps` cleanup bug already fixed in the other scripts.

Regression: suite 2564 passed, ruff and mypy clean; durable identity 31/31, revision
23/23, adopted stop 10/10, managed recovery 31/31 unchanged and now leaving no orphans.

## CausalXRay incident lifecycle (2026-11-29)

D-01..D-07. The incident already recorded the failure and the diagnosis — CausalXRay
builds five hypotheses and concludes `process_exited` from an attributed fault, and a
continuing failure continues one incident rather than opening sixty. What it did **not**
record was the other half: that a repair was proposed, what became of it, and whether the
service came back. A person reading the timeline saw a proposal and then nothing.

`MissionStore.record_incident_outcome` now attaches the settled attempt — id, state,
execution, action, detail, after-verdict, timestamp — and keeps a bounded history (10) of
repairs for one incident. It deliberately **does not touch `conclusion`**: a repair that
worked is not evidence the diagnosis was right, and rewriting it would turn a lucky fix
into a false certainty.

The hook lives in `reconcile_attempts`, not only in the runner's direct attempt path.
That distinction mattered: the first attempt put it in the runner, and the acceptance
failed because an approval-gated repair resumes through the approval route and never
passes through the runner. Both settle paths end in `reconcile_attempts`, so that is
where it belongs. `unresolved_attempts` now carries the attempt's `incident` so the
settle can find what to update.

### Acceptance: `scripts/acceptance/incident_lifecycle_live.py` — 16/16

Healthy mission → no incident. Real stop (approved) → **one** incident naming the
resource and symptom, carrying five hypotheses and concluding `process_exited`. Six
seconds of a continuing failure → still one incident. Repair parked, approved, recovered
→ the incident records `state: recovered`, `after_verdict: met`, and the execution id
that did it — while the conclusion is unchanged, `process_exited` before and after.

Unit coverage: `tests/unit/test_incident_outcome.py` (8 tests). Control: disabling the
recorder call fails 3 of them.

Regression: suite 2572 passed, ruff and mypy clean; coordination 13/13, identity 31/31,
revision 23/23, managed recovery 31/31, and no orphaned children.

## Dependency-aware recovery (2026-11-30)

E-01..E-06. Three genuine services, each whose health really depends on the one below:

    frontend → backend → upstream

Every service probes its dependency's health endpoint on each request, so stopping the
upstream breaks the backend with a real 503 and the backend breaks the frontend — no
status is assigned by hand anywhere.

### The claim, proven: `scripts/acceptance/dependency_recovery_live.py` — 38/38

Baseline: three managed processes (`proc_0001/0002/0003`), all three endpoints 200, all
three missions `met`, two `depends_on` edges persisted. Stop only the upstream (approved,
through the capability) — no downstream process is killed. The backend then answers
`503 dependency unreachable` and the frontend `503` through the chain, while their
**processes stay the originals**. All three missions observe `violated`, incidents open,
and the graph reads `backend-svc → upstream-svc`, `frontend-svc → backend-svc`.

The dependency gate blocks both downstream repairs (their missions name the down
dependency and perform **no** effect — a parked approval is not a cascade). One approved
upstream repair restarts it: `proc_0001 → proc_0004`. Then:

| Process | Before → after |
|---|---|
| upstream | `proc_0001 → proc_0004` (replaced, correct) |
| backend | `proc_0002 → proc_0002` (**unchanged**) |
| frontend | `proc_0003 → proc_0003` (**unchanged**) |

All three missions return to `met`, and the upstream incident records its recovery.

### Four defects found by building it — three pre-existing

1. **The dependency gate never fired.** `_service_status_now` called `asyncio.run`,
   which raises `RuntimeError: cannot be called from a running event loop` on the
   approval-resume path. `_blocked_by_dependency` swallowed the exception into `None`,
   so the check that refuses to repair a service whose dependency is down was disabled
   entirely — and indistinguishable from one with nothing to report. It now drives the
   coroutine on its own loop when one is already running, and records its failure on the
   runtime view (`recovery.dependency_error`) instead of swallowing it.
2. **A stale process row could override the live one.** A restart leaves the old stopped
   row beside the new running one under the same label; `observed_service_states` took
   the last, so a dead row could report a live service as down. A running row now wins.
3. **The graph was populated but unreadable.** There was no route at all; the first
   version of the new one filtered on a flat `source_key` the stored payload does not
   have, so every project appeared to have no relationships.
4. **My own acceptance bound all three services to one port.** Each wrote `proj/svc.py`,
   so two thirds died on "port already occupied" — the chain was testing that collision,
   not the dependency. Each service now has its own directory and program.

Unit coverage: `TestAStaleRowDoesNotOverrideTheLiveOne` (3 tests); control fails when the
running-row preference is removed. Regression: suite 2572 passed, ruff and mypy clean.

## Current state (2026-12-03, V7.6)

HEAD `c381348` at handoff (see `git log`). Everything internally executable is done and
verified; the remaining requirements need the owner (hardware, credentials, or an
authorization boundary).

- **Gates G01–G21** carry live/integration evidence; see `docs/V7_COMPLETION.md`.
  **G15 `VERIFIED_PACKAGED_RUNTIME`** on the final artifact. G22 (AI Studio)
  `NOT_STARTED` — not present; the generic OpenAI-compatible transport is the model path,
  and **real production inference** (real `mist-8b`, 14/14) is proven on this machine.
- **Packaged artifact:** `desktop/release/ActionMesh-6.8.0-arm64.dmg`,
  154,921,254 bytes, sha256 `13921e84…2eb3ca`, built from `25cc24d`, ad-hoc signed;
  immutable per-build manifest plus `BUILD-MANIFEST-arm64.json` in `desktop/release/`,
  and a copy in `docs/project/release/`. Built network-independently from the
  verified local Electron dist (the ECONNRESET workaround is now in the canonical script).
- **V7.6 fixes:** canonical build resolves a verified local Electron dist (no re-fetch);
  first-run policy is explained in `/ready` and Settings, and the operator can point the
  app at their own policy file; the redundant recovery proposal is suppressed while an
  equivalent attempt is in progress (proven 16/16 live); mission detail reports
  `dispatches` separately from `repairs`; receipts confirmed durably written to the audit
  chain and bound to the approval.
- **Regression:** full suite **2769 passed, 19 skipped, 0 failed** (1029 subtests);
  security 226; desktop 283. **V7.6 follow-on:** Vantage wire contract served + proven
  with Vantage's own client 11/11 (`d7b4368`); real mist-8b model→verified action 7/7;
  socket dir hardened; recovery correctness 16/16; packaged `/vantage/v1/discover` ok.

**Next:** owner acceptance only — `docs/project/OWNER_ACCEPTANCE.md` (OA-01..OA-07) and
authorizations B1–B9 (B1–B2 done). Nothing there is engineering blocked internally.

## Acceptance temp-dir cleanup inventory (needs owner OK to delete)

Acceptance scripts create disposable dirs under `$TMPDIR` (`/var/folders/…/T/`) and
clean up their own on success; interrupted runs and the grader-style checks leave some
behind. As of 2026-12-03 there are **341 `am-*` dirs, ~3.7 GB**. A prior `rm -rf` was
denied, so these are **left in place**; this is the inventory to target explicitly if you
want them removed. No live process is using them (`pgrep am-pkg-accept|svc.py|uvicorn
actionmesh` is empty). They contain only disposable copies/profiles, no user data.

| Prefix (acceptance-owned) | Count | Notes |
|---|---|---|
| `am-stage-*`, `am-guard-*` | 84 | unit-test fixtures (`build_release.test.js`, guard tests) |
| `am-rs-live-*` | 66 | restart / reconciliation live runs |
| `am-pkg-*` | 21 | packaged-acceptance staging + mounts |
| `am-managed-*`, `am-dependency-*` | 39 | managed-service / dependency live runs |
| `am-mprecon-*`, `am-deid-*`, `am-meshlink-*` | 42 | adoption, durable-identity, meshlink live runs |
| others (`am-vantage`, `am-revision`, `am-mcp-*`, `am-skillforge`, `am-edf-*`…) | remainder | per-script disposable profiles |

A safe, targeted cleanup you can run yourself (only these prefixes, never a broad
wildcard):
```bash
find "${TMPDIR:-/tmp}" -maxdepth 1 -type d -name 'am-pkg-accept.*' -prune -exec rm -rf {} +
```
Repeat per prefix you want cleared. The repo never deletes these on your behalf.

## Next executable requirement

*(Superseded 2026-12-02 — ProofRoute receipts E-01..E-07 are implemented and live; the
dependency-aware receipt attribution is in `recovery_receipt.py` and rendered in the
desktop incident view. See "Current state" above.)*

**Complete ProofRoute recovery receipts** (E-01..E-07). The receipt already binds mission,
incident, proposal, attempt, execution and before/after observations; dependency-aware
recovery needs to record which resource was repaired and which downstream resources were
observed unchanged, so a receipt cannot imply a downstream mission repaired itself.

The journal work earlier listed here is done: `actionmesh/voiceos/effect_journal.py`
records intent and captures before dispatch, and the apply route calls it.

## Security review — findings and repairs (2026-11-29)

Found by reviewing the routes against `/execute`, not by a test failing.

1. **A request body could supply the policy it was judged by.** `_context` accepted
   `policy` from a payload. The ParallelWorld apply built its own allow rules from the
   graph it had just made, so a HIGH-risk write and a rollback could run with no
   `file.write` consent — while `/execute` of the same capability was denied. The
   session runner had the same shape through a persisted `run_policy`. Fixed: every
   consequential route passes the standing policy, a payload policy is refused, and
   `run_policy` is removed from the model.
2. **`device.files.create` overwrote existing files.** It opened `O_TRUNC`, so creating
   an existing path destroyed its content and reported "created" — while a preview of the
   same plan refuses exactly that. It now opens `O_EXCL` and refuses with a typed
   conflict; replacing a file is an edit.
3. **A refused approval was un-claimed and advertised.** On refusal the route put the
   binding back to `pending` while dropping the parked execution, so the action offered
   an approval that could no longer happen. A refusal now records `refused` and stays
   closed.
4. **The standing policy file was writable by a file capability.** `Workspace` confines a
   path to the root and refuses denied names, but an ordinary filename passed, so a
   model-generated `device.files.edit` could rewrite the policy it is judged by and widen
   its authority at the next restart. The workspace now denies the configured policy
   file's basename when that file lives under the root.
5. **A restored run resumed under its stored policy.** `reconcile_interrupted` rebuilt a
   parked run's context from the payload saved when it parked, including that moment's
   rules — so a policy tightened in between did not reach a pending approval. The restored
   context now takes the policy in force now; an engine that cannot say what that is
   restores the deny-everything policy. Stored grants are kept, and authorization runs
   again over them, so a revoked consent still refuses.
6. **The orchestrator substituted an allow for an empty policy.** `_context_for` replaced
   an empty policy with `ALLOW` for the step's action type, so a deployment with no policy
   file (allowed nothing) could still run a HIGH-risk write subject to approval. The
   caller's policy is now what runs. This is on the path every voice session and manual
   automation uses, found by the independent route audit and confirmed live.
7. **The automation run route built its context without the standing policy**, so `_context`
   fell back to an empty policy and every saved automation was denied under a configured
   deployment. It passes the standing policy now.

### Authority checks that hold (verified, not assumed)

- An explicit `deny` in the standing policy refuses a recovery proposal even for an
  APPROVAL_REQUIRED mission; a mission's recovery mode does not override policy.
- `allow` in policy plus no consent still refuses — policy permits, consent authorizes.
- A stored session written before `run_policy` was removed drops the field on load, so
  historical data cannot become current authority.
- Denied basenames (`.env` and the rest) are refused for edit, create and trash, not
  only for reads.
- A policy tightened after a run parked reaches its approval: the resumed run is denied,
  and an engine with no current policy denies too (negative control: restoring the
  pre-fix stored-policy behaviour fails both tests).
- An empty policy denies a session step and writes nothing (negative control: restoring
  the blanket-allow substitution fails it).

## Durable RealityFork (2026-11-29)

The apply now records each operation's intent and captures the content an undo would
restore **before** dispatching, and records the observed result after, in the mission
store. An operation whose result was never observed settles `uncertain`, never applied,
so it cannot be compensated from a guess. `compensation_eligibility` refuses on unknown
effect, newer change, revoked authority or expired capture — each with its own reason —
and survives a restart because nothing reads memory. A negative control that skips the
capture write fails four tests, including restart eligibility.

## Route-authority matrix (bounded audit, 2026-11-29)

Every path that reaches a side effect, and where its authority comes from. "Standing"
means `app.state.standing_policy`, loaded from `ACTIONMESH_POLICY_FILE` at construction;
consent is always the authenticated actor's, read at dispatch.

| Entry point | Policy source | Consent | Approval | Notes |
|---|---|---|---|---|
| `POST /execute` (api.py:2269) | standing, explicit | actor/credential | HIGH/CRITICAL → ASK | request body cannot carry one |
| `POST /parallelworld/previews` (5880) | standing, explicit | actor | — | no longer self-authorized |
| `POST /parallelworld/previews/{id}/apply` (6053) | standing, explicit | actor | per capability | undos use the same policy |
| `POST /voiceos/sessions/{id}/run` → `orchestrator.advance` (3793) | standing, explicit | actor/credential | per step | `run_policy` removed |
| Continuum `run_action` (11 sites) | standing via the injected lambda | `voiceos-local` | per capability | one gateway, not a second engine |
| `POST /approvals` → `engine.resume` (2577) | current standing on restore | current grants | the approval itself | one-shot claim; refused stays closed |
| Recovery (`RecoveryRunner`) | `PolicyAuthorizer` → engine evaluate | current grants via `grants_now()` | proposal `requires_approval` | cannot exceed an ordinary action |

Read-only and planning routes do not dispatch. The audit confirmed no route builds its
own rules, and `_context` refuses a payload policy outright.

## Managed-service recovery — verified live (2026-11-29)

One backend instance, one disposable service, one run's ids throughout. 31/31:

| Step | Evidence |
|---|---|
| Service absent | confirmed before anything started |
| Started through the capability after approval | `proc_0001`, agent-owned |
| Identity and health | `state: running`, real HTTP 200 |
| Mission | `met` |
| Stopped through the capability (approved: HIGH risk) | port refused |
| Mission | `violated` |
| Repair proposal | real pending approval |
| **Before approval** | service still down |
| Approved | dispatched, `success` |
| Registry ownership | **`proc_0002`**, running and healthy |
| Mission | `met` |
| Attempts | 2 dispatches, 2 attempts — one per dispatch |
| Receipt | verifies, names the mission |
| Monitoring | `active`/`met` |

Two product defects were found by running it, not by reasoning:

1. **Every repair replayed the first.** The adapter used the proposal digest as the
   executor's idempotency key, and a digest is identical for every repair of one
   condition — so a second start returned the first run's cached success in 2 ms,
   dispatching nothing while the service stayed down. Each dispatch now keys on its own
   attempt id.
2. **A restart leaves the old process row behind**, so `device.server.status` reports two
   servers with one label. The observer's flatten and the provider's health lookup both
   took the first match — the dead one — and reported a live service as `UNKNOWN`. Both
   prefer the running row now, and the provider probes health per row rather than
   skipping it when a service id is supplied.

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