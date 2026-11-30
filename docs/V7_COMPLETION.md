# V7 completion tracker

One authoritative record of what is actually done. `IMPLEMENTED` is never `ACCEPTED`.

**Baseline at start:** branch `main`, HEAD `44e9227`, tree clean. Desktop 6.8.0,
backend 0.2.0, API contract 1. Schemas: core v5, mission v4, project-goal v13.
Backend **2,578 collected = 2,575 passed + 3 skipped**; desktop 244/244.

The 3 skips are one external prerequisite, not untested code: **macOS Accessibility
permission is not granted on this machine** (`tests/unit/test_agent_provider.py:943,
954, 973` report "no accessibility tree on this machine").

## Execution mode

**Real parallel agents are available in this session.** Work is dispatched to
independent subagents with exclusive file ownership and runs concurrently; integration
happens here. Every commit records which worker authored which hunk, and a worker's
claim is checked against its diff before it is reported as done.

## Gates

| Gate | Requirement | Status | Evidence |
|---|---|---|---|
| G01 | Durable ProofRoute receipts written to the audit chain | `IN_PROGRESS` | — |
| G02 | Real RealityFork apply + compensation | `IN_PROGRESS` | investigation complete |
| G03 | Cross-backend approval race safety | `NOT_STARTED` | single-process case covered by one-shot claim |
| G04 | Event-driven restart reconciliation | `NOT_STARTED` | `restart_live.py` uses a 3s delay |
| G05 | Real Electron UI acceptance | `NOT_STARTED` | endpoints 17/17; window never opened |
| G06 | Real model inference | `BLOCKED` | `EXTERNAL_PREREQUISITE`: no credential. `AVAILABLE_PROVIDERS` is `{anthropic, desktop}`; `ANTHROPIC_API_KEY` unset, `ACTIONMESH_PROVIDER_BRIDGE_SOCKET` unset (the bridge needs the Electron main process running) |
| G07 | Independent MissionForge missions | `VERIFIED_INTEGRATION` | template compiles through real route |
| G08 | Voice acceptance | `NOT_STARTED` | — |
| G09 | MCP integration | `NOT_STARTED` | — |
| G10 | SkillForge execution | `NOT_STARTED` | — |
| G11 | Physical multi-device | `NOT_STARTED` | no second device; `EXTERNAL_PREREQUISITE` |
| G12 | Vantage bridge | `NOT_STARTED` | separate repo, not accessed |
| G13 | Independent security review | `NOT_STARTED` | — |
| G14 | Performance measurements | `NOT_STARTED` | — |
| G15 | Packaged release acceptance | `NOT_STARTED` | 0.2.0 DMG exists; not driven |
| G16 | Integrated end-to-end demonstration | `NOT_STARTED` | — |
| G17 | Final regression + migration | `NOT_STARTED` | — |
| G18 | Independent release review | `NOT_STARTED` | — |

## Already verified live (preserved, not re-run casually)

| Area | Score | Script |
|---|---|---|
| Dependency-aware recovery, 3-service chain | 38/38 | `dependency_recovery_live.py` |
| Managed-service recovery | 31/31 | `managed_recovery_live.py` |
| Durable attempt identity | 31/31 | `durable_attempt_identity_live.py` |
| Restart, three kill placements | 43/43 | `restart_live.py` |
| Cancellation and revocation | 23/23 | `cancel_revoke_live.py` |
| Service-definition revisions | 23/23 | `service_revision_live.py` |
| Managed-process adoption | 20/20 | `managed_process_restart_live.py` |
| CausalXRay incident lifecycle | 16/16 | `incident_lifecycle_live.py` |
| Legacy ledger migration | 15/15 | `legacy_ledger_live.py` |
| Cross-mission coordination | 13/13 | `cross_mission_coordination_live.py` |
| Adopted-process stop | 10/10 | `adopted_process_stop_live.py` |
| Mission control endpoints | 17/17 | `mission_control_live.py` |

## G01 — Why receipts are not yet evidence

`RecoveryReceipt` exists and binds mission, incident, proposal, digest, approval,
attempt, execution, before/after observation, verdict and budget — but it is built
**only** by the GET route (`api.py:3383`) from stored attempt rows. Nothing appends it
to the audit chain, so it is reproducible, not tamper-evident.

Its `signature` field is an **unkeyed SHA-256** over its own fields
(`recovery_receipt.py:131-133`). That detects a change after issue; it does not prove
who issued it. The docstring says so, and the tracker will not upgrade that claim.

Missing for G01: an append-only audit record per settled attempt, carrying the receipt
body plus supersession linkage, written durably at settlement rather than on request.

## G02 — Why compensation is not yet real

To be completed from the RealityFork investigation. What is already known: preview,
manifest and digest machinery exist, and a real-filesystem rollback test exists, but no
live apply-and-compensate acceptance has ever been run.

## Blockers requiring the user

| Blocker | Why it cannot be completed here |
|---|---|
| G06 real model inference | No credential: `ANTHROPIC_API_KEY` unset and the desktop bridge socket is only present while the Electron main process runs with a key in the OS keyring |
| G11 physical multi-device | Needs a second physical device paired on the network |
| G08 physical microphone | Needs OS microphone authorization |
| G05 accessibility-dependent UI paths | Needs macOS Accessibility permission |
| G12 Vantage live | Needs the separate Vantage repo running, authorized |
| G15 installation over the installed app | Needs explicit permission — will not overwrite |

None of these block G01–G04, G07, G09, G10, G13, G14, G17.