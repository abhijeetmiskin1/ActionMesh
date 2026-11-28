# Roadmap

*Derived from `docs/c42-*`, and the source. The
2026-11-08 acceptance run is recorded in
[Testing and Acceptance](TESTING_AND_ACCEPTANCE.md).*

## V7 durable development queue

This table is the single workspace queue for the V7→V10 mission. It is the
authority for what is being built, by which workstream, and what evidence exists.
`ROADMAP` P0–P3 below are retained as the historical record of pre-V7 work.

State vocabulary (exhaustive): `PENDING` · `IMPLEMENTING` · `VERIFIED_SOURCE` ·
`VERIFIED_TEST` · `VERIFIED_LIVE` · `PARTIAL` · `EXTERNAL_PREREQUISITE` ·
`DEFERRED` · `FAILED`.

File ownership exists so parallel workers cannot edit the same module. A row's
`Owner files` are the only files its implementer may change; anything shared is
listed under `Shared (supervisor)`.

| ID | Feature / version | Existing implementation | Dependencies | Security implications | Owner files | Acceptance criteria | Evidence | State |
|---|---|---|---|---|---|---|---|---|
| MX-0 | Phase Zero reconciliation (V7.0) | V6.4 report + working tree | — | None (read-only) | — | Report matches tree; provenance confirmed | [V6.4 report](V6.4-DELIVERY-REPORT.md), this session | VERIFIED_LIVE |
| MX-1 | Agent registration route (V7.0) | `DeviceRegistry.enroll` (local only, no route); `PairingService.redeem` | MX-0 | Device identity comes from a spent pairing code, never from the request body | `actionmesh/api.py`, `actionmesh/core/devices.py`, `actionmesh/core/pairing.py` | A paired credential can register its own device; a stolen credential for a forgotten device cannot resurrect it | `tests/unit/test_meshlink_agents.py` (5 checks), `scripts/acceptance/meshlink_live.py` live 16/16 | VERIFIED_LIVE |
| MX-2 | Agent heartbeat route (V7.0) | `DeviceRegistry.heartbeat` (no route); `LaptopAgent.heartbeat` local only | MX-1 | Only the credential's own device may heartbeat; no cross-device writes | `actionmesh/api.py` | Remote device shows online after heartbeat and offline after `stale_after_s` | `test_meshlink_agents.py` (3 checks), live 16/16 | VERIFIED_LIVE |
| MX-3 | Action serving to an agent (V7.0) | `LaptopProvider` handlers; `ExecutionEngine.resolve_device` refuses remote | MX-1, MX-2 | Actions must be authorized exactly as local ones: same policy engine, same consents, same approval; capability must be advertised by that device | `actionmesh/api.py`, `actionmesh/core/executor/engine.py` | A remote device can claim an authorized action and return a result through the existing verifier | `test_device_routing.py` (19), live: routed to `remote-live`, claimed over a real socket | VERIFIED_LIVE |
| MX-4 | Signed execution receipts (V7.0) | `ExecutionRecord`, audit chain | MX-3 | Receipt must bind device identity, execution id and result hash; must not leak content | `actionmesh/api.py`, `actionmesh/core/audit/` | Receipt verifies for the true device and fails for a tampered one | focused test | PENDING |
| MX-5 | Replay + duplicate-execution prevention (V7.0) | `_throttle`, pairing attempt budget | MX-3 | A repeated claim for the same execution id must not run twice | `actionmesh/api.py` | Second claim of the same execution is refused; no second side effect | `test_meshlink_agents.py::TestClaimAndComplete::test_a_claim_is_exactly_once`, live second-claim check | VERIFIED_LIVE |
| MX-6 | Remote cancellation (V7.0) | `ExecutionEngine` cancellation | MX-3 | Cancellation must be authorized to the cancelling actor | `actionmesh/api.py` | A claimed-but-unfinished action stops and reads `cancelled`, never `success` | `test_meshlink_agents.py` cancellation-after-claim (409), `cancel_requested` on claim | VERIFIED_TEST |
| MX-7 | Devices setup wizard UI (V7.0) | Devices view, pairing card | MX-1..MX-6 | Must show real state; no placeholder metrics | `desktop/ui/app.js`, `desktop/ui/index.html` | Enroll → validate → capabilities → revoke all work against the real backend | live app: `Agent 0.2.0` + `Can be routed work` render real state; raise-ceiling deferred (no route) | PARTIAL |
| MX-8 | Instantiate an independent agent identity in the packaged runtime (V7.0) | `LaptopAgent` | MX-1 | Same code, separate process, no new engine | `actionmesh/agent/presence.py` | Two independent processes can register and serve concurrently | live harness | PENDING |
| IC-1 | IntentCompiler typed goal compilation (V7.1) | `voiceos/planner.py`, `workflows.py` | MX-3 | Compiled plan is untrusted data; cannot mint grants | `actionmesh/voiceos/planner.py` | Multi-step request compiles to typed graph with success conditions | `tests/unit/test_intent_compiler.py` (19), live app: `needs_clarification` + question via `/plan` | VERIFIED_LIVE |
| TS-1 | TrustSwitch routing + privacy classification (V7.2) | `voiceos/llm.py`, `desktop/app/providers.js` | IC-1 | Local-only mode must be enforced, not advisory | `actionmesh/voiceos/llm.py` | Sensitive context never leaves for a cloud provider unless authorized | `tests/unit/test_trust_switch.py` (28); privacy routing + breaker proven in unit scope | VERIFIED_TEST |
| AA-1 | AgentArena specialist orchestration (V7.3) | orchestration modules | IC-1 | All side effects via existing engine; no credentials to agents | `actionmesh/voiceos/orchestrator.py` | Critic can reject a proposal; nothing executes without policy | focused test | PENDING |
| PR-1 | ProofRoute observation provenance + receipts (V8.0) | `core/verification`, audit | MX-4 | Must not call two same-source checks independent | `actionmesh/core/verification/` | VERIFIED/VIOLATED/UNKNOWN/CONFLICTING/REQUIRES_USER all reachable | focused test | PENDING |
| RF-1 | RealityFork compensation journal (V8.1) | `agent/parallelworld.py` | MX-0 | Irreversible ops must be classified, never silently "rolled back" | `actionmesh/agent/parallelworld.py` | Preview→approve→apply→verify→compensate in a disposable project | live harness | PENDING |
| CX-1 | Continuum X goal groups + escalation (V8.2) | `voiceos/project_goals.py` | RF-1 | Recovery still approval-controlled; no fake recovery | `actionmesh/voiceos/project_goals.py` | Dependencies, groups, cooldowns, expiry all observable | focused test | PENDING |
| CX-2 | CausalXRay diagnostics (V8.3) | `voiceos/diagnosis.py` | PR-1 | Timing correlation is not causality | `actionmesh/voiceos/diagnosis.py` | Ranked hypotheses each carry supporting evidence | focused test | PENDING |
| VI-1 | Visual Intelligence X (V9.0) | `agent/desktop.py`, visual view | VI-0 | Never capture protected fields; screenshots stay local | `actionmesh/agent/desktop.py` | Accessibility-first resolution; before/after observation | live app acceptance | PENDING |
| EM-1 | Evidence Memory (V9.1) | existing persistence | PR-1 | Unverified statements never become facts | `actionmesh/voiceos/store.py` | Provenance + expiry + deletion honored | focused test | PENDING |
| CS-1 | Capability SDK + MCP gateway (V9.2) | `core/registry` | CS-0 | Advertised tools are untrusted until approved | `actionmesh/core/registry/` | Plugin declares full contract; unapproved tool refused | focused test | PENDING |
| UC-1 | Unified Control Center (V10.0) | desktop views | all | Every screen reads real state | `desktop/ui/` | Loading/empty/degraded/denied/offline/failure states present | live app acceptance | PENDING |

### Phase Zero findings (2026-11-28)

| # | Check | Result |
|---|---|---|
| 1 | Git state | HEAD `b15e592`, branch `main`, V6.4 work uncommitted (17 modified, 16 untracked) — matches the report |
| 2 | r11 manifest | SHA-256 `725be25b…7f88a0` matches the report; revision `b15e592`; ad-hoc, strict pass |
| 3 | Native helper bundled | `runtime/app/actionmesh/agent/_native/actionmesh-procident`, byte-identical to dev build, `rwxr-xr-x`, runs from inside the bundle |
| 4 | Debug ports | No `--remote-debugging-port` in any source or packaged file; it appeared only on supervisor command lines |
| 5 | Acceptance leftovers | Project `Acceptance Docs`, goal `Demo run of show exists`, consent `file.read` (all 2026-11-27T17:xx) were created by the V6.4 run and await owner decision. The other 7 consents predate it (2026-11-08…10) and are the user's own |
| 6 | Keychain prompt | Recorded as external prerequisite; not bypassed |
| 7 | Route/capability counts | 100 route objects (96 excluding OpenAPI surfaces, 37 under `/api/v1`, 86 unique paths), 68 capabilities, `SUPPORTED == IMPLEMENTED` — report's figures confirmed |

## P0 — Security, execution correctness, essential integrations

| # | Objective | Current state | Required files | Dependencies | Acceptance criteria | Verification | External prerequisites |
|---|---|---|---|---|---|---|---|
| P0-1 | Live-verify MPRIS media against a real player | **DONE (2026-11-08)** — mpv on an isolated Debian D-Bus session | `actionmesh/agent/media.py`, `tests/e2e/test_phase4_live_acceptance.py` | Linux with a dedicated MPRIS player | Status, play, pause and volume confirmed by player readback | Opt-in mpv test passed. A separate run also confirmed local file opening | Linux session bus and test player |
| P0-2 | Live browser acceptance | **DONE (2026-11-08)** — real Electron bridge on macOS | `desktop/app/browser_window.js`, `tests/e2e/` | Electron app + backend | Public-site navigation and search, plus click and sign-in handoff on a controlled page | Real readback from Example Domain, DuckDuckGo, IRCTC and Zomato. Loopback click reached the gate and a second click was refused | Electron bridge and network access for public sites |
| P0-3 | Verify CSP + header posture in the Electron shell | **DONE (2026-11-04)** — CSP verified at `desktop/ui/index.html:5`: `default-src 'none'; script-src 'self'; style-src 'self' 'unsafe-inline'; img-src 'self' data:; font-src 'self'; connect-src 'none'; form-action 'none'; base-uri 'none'` | `desktop/ui/index.html` | — | CSP documented in [SECURITY_MODEL.md](SECURITY_MODEL.md) with a test | Source read, 2026-11-04 | — |
| P0-4 | Refresh stale root docs (`README.md` status table/counts) | **DONE (2026-11-04)** — README/PROJECT/CURRENT_STATUS/ROADMAP rewritten with source-verified numbers (60 ops, 49 routes, CSP, 150 MB deb, fail-closed submit, MPRIS not live-verified); "What is NOT done / BLOCKED" added; historical counts labeled | `README.md`, `PROJECT.md`, `docs/project/CURRENT_STATUS.md` | This documentation package | Counts match source; historical labeled | Grep cross-check of every number; `test_voiceos.py` 40 passed | — |

## P1 — Actual user-facing capabilities

| # | Objective | Current state | Required files | Acceptance criteria | Verification |
|---|---|---|---|---|---|
| P1-1 | Real vendor integrations (C13) | Intentionally deferred; `real_base.py` boundary only — NOT IMPLEMENTED | `actionmesh/providers/` | At least one real provider behind `RealProviderBase` with credentials + failure behavior | Unit + security-boundary tests; live run with a real account |
| P1-2 | Real booking/ordering | Definitions + confirmation gates exist; `booking.submit`/`order.place` fail closed (`PERMANENT`, no payment backend) — EXTERNALLY BLOCKED | `agent/definitions.py`, `providers/payments.py` | One real booking flow end-to-end (or explicit decision to keep mock-only) | Fixture e2e + live acceptance |
| P1-3 | Additional AI providers (OpenAI/Gemini/compatible) | Python `AVAILABLE_PROVIDERS = {"anthropic", "desktop"}` (`llm.py:115`); `UnwiredProvider` names the gap. Desktop JS has 4 `implemented: true` transports (`providers.js`) but they are JS-only / bridge-routed — NOT IMPLEMENTED as Python providers | `voiceos/llm.py`, `desktop/app/providers.js` | A second real provider selectable in the UI end-to-end | `test_llm_generation.py`, `test_model_bridge.py` extensions |

## P2 — Product completeness and usability

| # | Objective | Current state | Acceptance criteria |
|---|---|---|---|
| P2-1 | Fresh packaging run (deb/AppImage/NSIS/dmg/APK) and artifact check | `.deb` present (150 MB, `desktop/release/ActionMesh-0.1.0-amd64.deb`, 2026-11-04); AppImage/NSIS/dmg/APK install not freshly verified in this pass | `npm run dist:*` succeeds on a clean checkout; APK installs on a device |
| P2-2 | Live device/agent pairing acceptance | Pairing implemented + adversarial tests; no live device run recorded — BLOCKED in this pass | End-to-end phone→laptop pairing + one real execution, recorded |
| P2-3 | Accessibility/contrast pass on the light theme | Tokens exist with contrast comments (`--ink-soft`, `--warn-ink`) | Documented contrast ratios; no visual regression |

## P3 — Optional expansion

| # | Objective | Current state | Notes |
|---|---|---|---|
| P3-1 | Dark theme | Light only (`styles.css`) | Only on explicit requirement |
| P3-2 | Additional website workflow templates | `website_workflows.py` has restaurant/train | Follow the C42 pattern; gate on real demand |
| P3-3 | Multi-device mesh beyond laptop agent | Devices + identity exist; agent is laptop-scoped | Architectural; do not fork the pipeline |

## Explicitly out of scope

- A second execution engine, second browser, or second approval system
  (forbidden by `docs/c42-execution-contract.md` §0).
- Any change that weakens the security invariants in
  [SECURITY_MODEL.md](SECURITY_MODEL.md).
- Claiming live verification from fixture tests; `REQUIRES_USER` or
  unverified is never success.

## Remaining Jarvis work plan

| Order | Deliverable | Completion check | Prerequisite |
|---|---|---|---|
| 1 | Make task progression single-owner and preserve outcome across retries, interruption and approval. | Two simultaneous requests advance a session once. Reading a running task cannot overwrite its checkpoint. A stopped task never dispatches its next step. | Existing executor and session store. The desktop backend uses a single server process. |
| 2 | Make voice sessions reliable on macOS, including follow-up commands, interruption and microphone errors. | Record a live two-turn conversation on the target Mac, verify a task result, then confirm the mic closes on stop. | Microphone permission and working transcription for the active audio model. |
| 3 | Add GitHub and Google Workspace read capabilities. Start with repository and issue lookup, Drive search and Calendar lookup. | Each action identifies its source, respects account scope, handles denied or expired credentials, and has fixture plus live acceptance. | Authorized test accounts and connector credentials. |
| 4 | Add bounded, evidence-driven planning. Feed permitted observations into the next planning decision and pause for missing information. | A multi-step task can change its next action after a real observation, with a step budget and safe stop on denial, ambiguity or unverifiable results. | Typed, independently verifiable tool capabilities from earlier phases. |
| 5 | Build product comparison and order review. | Compare matching products using retailer, delivered price, availability and timestamp. Present the exact cart and total before approval. Confirm completion from a retailer receipt. | A retailer or comparison data source and a test checkout account. |
| 6 | Complete media and release acceptance. | Image output works through a real provider. Live voice, connectors, browser, recovery and permission checks pass on the packaged Mac build. | Image provider endpoint and test credentials. |

The same ActionMesh policy and executor apply at every stage. External reads and
writes use separately registered capabilities, and the planner cannot grant itself
access or approve a purchase.
