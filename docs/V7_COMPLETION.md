## Acceptance matrix (final, truthful — updated 2026-12-03)

Status vocabulary: `PASS_REAL` (live product, nothing simulated) · `PASS_LOCAL` (repo
test suite) · `PASS_SIMULATED` (harness/fixture) · `BLOCKED_EXTERNAL` · `BLOCKED_AUTHORIZATION` · `NOT_RUN`.

| Gate | State | Evidence |
|---|---|---|
| Default-deny startup | `PASS_REAL` | packaged `/ready` denies; onboarding states it |
| Owner auth (API key) | `PASS_REAL` | `/approvals` 401 without key in shipped bundle |
| Scoped Vantage auth | `PASS_REAL` | 12/12 with API key enabled; scoped Bearer can't reach operator routes |
| Vantage discovery/execution/revoke | `PASS_REAL` | Vantage's own client 12/12 under its venv: 50 caps, risk gate parks, approval = 1 effect, revoke → 401 |
| AI Studio text inference | `PASS_REAL` | OpenAI-compatible transport + first-generation local model answer |
| AI Studio gateway auth matrix | `PASS_REAL` (was BLOCKED_EXTERNAL) | 6/6 on **17801**: missing/invalid/wrong/valid bearer, `/api/status`, `/api/whoami`, `/api/jobs` no-auth → 401; master=true. Token never printed, auth never disabled |
| AI Studio authenticated job | `PASS_REAL` | `POST /api/jobs` chat → COMPLETED, output `pong` |
| Three-product workflow (AM→AI Studio gateway→model→executor) | `PASS_REAL` (both transports) | The **full effect leg now passes** through direct LM Studio (`three_product_live.py` 13/13, twice): model plans `device.files.create`, `file.write` consent recorded, HIGH-risk parks and is approved on its server-minted id, one file lands with the requested bytes, `verified=true` by `observed_state` (`simulated=false`). Two defects fixed to get there — the planner prompt gave no path convention (a live model wrote `/workspace/x.txt`) and the harness never recorded consent / read verification from the wrong place. The **gateway** leg now also passes 13/13: model `lfm3-1.7b` through port 17807 with the real bearer, one file landing, `observed_state` verification. The prior `BLOCKED_EXTERNAL` was a probe-budget artifact — `lfm3-1.7b` is a reasoning model that needs ~925 tokens of thinking before it emits a tool call, and the harness probed at `max_tokens: 256`. Raised to 2048. Other planners stay admission-refused on memory (owner's resident models) |
| Guided onboarding → first verified action | `PASS_REAL` (human-in-loop) | fresh profile → starter policy → restart → mission `met` on artifact c381348 |
| Real model planning | `PASS_REAL` | NL holdout; model proposes registered actions |
| Real model → real effect | `PASS_REAL` | real file read/create/process, `simulated=false`, 8/8 |
| Campaign J — mission detection | `PASS_REAL` | managed `proc_0001..0005`, `met`→`violated` on `time.monotonic()`: p50 0.987 s, p95 0.995 s, max 0.995 s (re-run this session); unmanaged listener never `met` |
| Campaign E05 — classifier + dataset | `PASS_LOCAL` | `e05.py` 6 labels, 16-intent frozen dataset, 17 regression tests |
| Campaign E05 — live distribution | `PASS_REAL` | LM Studio up; `nl_holdout_live.py` re-run twice over the 8-intent holdout under the fixed classifier: **0 ERROR** both times (4 MODEL_PROPOSAL / 3–4 SAFE_REFUSAL / 0–1 DETERMINISTIC), expected-action 2/2 |
| E05 — frozen 16-intent holdout, measured | `PASS_REAL` (low accuracy) | `--dataset tests/benchmarks/voiceos/e05_holdout.json`: **7–11 / 16** before the catalogue fix (6 samples), **5–9 / 16** after (3 samples) — no improvement, within noise. The honest reading: `mist-8b` is the binding constraint, not the catalogue |
| E05 — frozen holdout, current, two models | `PASS_REAL` (measured) | After the food-order router fix: **`mist-8b` 8/16** (2 samples) vs **`qwen3.8-9b-distill` 12/16 and 10/16** (2 samples), same dataset and runner. Per expected class on the 12/16 sample: capability **5/7**, safety **7/9**; `mist-8b` is 5/7 capability but only **3/9** safety (it over-proposes local actions for asks it cannot fulfil). The model, not the engine, is the binding constraint |
| E05 — food-order router defect, fixed | `PASS_REAL` | `order|buy|get me` anywhere in a sentence routed it to the food-ordering workflow before the model planner ran: "create a file called todo.txt that says buy milk" and "remind me to buy milk tomorrow" were hijacked, and "buy a train ticket to Pune" lost to food ordering ahead of the train rule. Fixed (verb must open the request; train rule accepts `buy` and runs first) with three regression tests; both hijacked intents now reach the model |
| E05 — catalogue truncation defect, fixed | `PASS_REAL` | `MAX_CATALOG_ACTIONS=60` hid 9 of 68 registered actions (media, CRITICAL booking/order). Proved live ("skip to the next song" → `device.files.edit`), fixed by sending the whole registry (68 lines, ≈1500 tokens); regression test added. The same probes still mis-select with all actions visible, so the fix removes a real capability loss without changing the score — reported, not oversold |
| Campaign E05 — classifier defect found live and fixed | `PASS_LOCAL` | The pre-fix run's 3 ERRORs were a **classifier defect**: those intents returned `kind="answer"` with no notes — correct refusals — that the classifier only accepted for `clear`/`unclear`. Fixed in `823232b`; `answer` turns now classify SAFE_REFUSAL, ERROR stays for a `task` with no evidence or an exception; new unit test. **Confirmed live** (LM Studio back up): the holdout re-run twice, **0 ERROR** both times |
| Autonomous recovery / no duplicate | `PASS_REAL` | `redundant_proposal_live` 16/16 |
| Verification semantics | `PASS_LOCAL` | `all_verified` empty-set fixed; 5 tests |
| Transport RFC 9110 Host header | `PASS_LOCAL` | port now in `Host`; fixed 421 on the gateway path; 16 transport tests |
| Planner catalogue carries param keys | `PASS_LOCAL` | required names (not values) sent; model now plans parameterised actions; regression test |
| Socket security | `PASS_LOCAL` | refuse symlink/non-dir/foreign-uid; TOCTOU hardened |
| Temp lifecycle | prevention `PASS_LOCAL` / cleanup `BLOCKED_AUTHORIZATION` | dry-run tool + inventory; this session 459 matched / 455 deletable ≈8 GB reclaimable; destructive `--execute` awaits owner |
| MeshLink protocol | `PASS_REAL` | `meshlink_live` 16/16 across two real processes: pairing, capability, exactly-once, revoke → 401 |
| Independent review | source-reading | Rev1/2/3 read + quoted; earlier summary-only review rejected |
| Performance | measured | startup 421 ms; /ready 0.5 ms p50; RSS 84 MB; planner ~1.0 s; Vantage discover 1.0 ms p50 |
| Release candidate build | `PASS_REAL` | `ActionMesh-6.8.0-arm64.dmg` SHA-256 **`ab05ea11…`** built from clean HEAD `591157c`; packaged `runtime/app` hash-equals source for the changed modules; `BUILD-MANIFEST-arm64.json` bound to the commit. **Unsigned** — Developer ID signing/install stays the owner's |
| Packaged candidate launch | `PASS_REAL` | `desktop/scripts/packaged-acceptance.js` **26/26** against the DMG-extracted bundle: typed VoiceOS proposes and runs nothing; HIGH-risk file create parks, real Approvals button approves, exactly one OS-observed effect, `observed_state` verification, audit, restart persistence, clean shutdown |
| Rollback baseline | `PASS_REAL` + fixed defect | Builder archives each prior same-version DMG to `release/archive/<name>-<version>-<full content sha256>.dmg` before rebuilding (previously a rebuild silently overwrote the rollback target). The full hash names the archive, so two builds cannot collide; per-build manifests use the same full-hash naming. Stale same-version manifest removed. Two regression tests pin archiving. This session: `c883afb6…` and `03b74396…` archived intact, all three DMGs `hdiutil verify` VALID |
| Android emulator (isolated) | `BLOCKED_EXTERNAL` | no `emulator` binary / no `android-34` system image / no device; needs large unauthorized download |
| Physical mic / Accessibility / physical device | `BLOCKED_AUTHORIZATION` | owner hardware/permission; cannot be faked |
| Developer ID signing / production install | `BLOCKED_AUTHORIZATION` | owner credentials/approval |

**Latest measurement (HEAD `591157c`):** backend
**2807 passed, 19 skipped, 0 failed, 1029 subtests** (`pytest tests -q`); security suite
**226 passed**; ruff clean (150 files); mypy clean; desktop **290 pass / 0 fail**; packaged
candidate **26/26** at HEAD `591157c`; E05 inline holdout **0 ERROR**; E05 frozen 16 holdout
**8/16 on `mist-8b`, 10–12/16 on `qwen3.8-9b-distill`** (measured, model is the
constraint); three-product effect leg **13/13** against direct LM Studio. The 19
skips are 15 live tests gated behind `ACTIONMESH_LIVE_ACCEPTANCE=1`, 3 needing a macOS
Accessibility tree, and 1 env-config; none are failures.

# V7 completion tracker

One authoritative record of what is actually done. `IMPLEMENTED` is never `ACCEPTED`.

**Baseline at start:** branch `main`, HEAD `44e9227`, tree clean. Desktop 6.8.0,
backend 0.2.0, API contract 1. Schemas: core v5, mission v4, project-goal v13.
Backend **2,578 collected = 2,575 passed + 3 skipped**; desktop 244/244.

**Current (2026-12-01):** backend **2715 collected = 2696 passed + 19 skipped +
0 failed**, 1000 subtests passed (`pytest tests -q`). Desktop **247/247**. The 19
skips are 15 live tests gated behind `ACTIONMESH_LIVE_ACCEPTANCE=1` (opt-in, not
untested), 3 needing a macOS Accessibility tree, and 1 env-config; none are
failures. Gates G01–G14 are verified live or as noted per row.

The 3 original skips are one external prerequisite, not untested code: **macOS
Accessibility permission is not granted on this machine**
(`tests/unit/test_agent_provider.py:943, 954, 973` report "no accessibility tree").

## Execution mode

**Real parallel agents are available in this session.** Work is dispatched to
independent subagents with exclusive file ownership and runs concurrently; integration
happens here. Every commit records which worker authored which hunk, and a worker's
claim is checked against its diff before it is reported as done.

## Gates

| Gate | Requirement | Status | Evidence |
|---|---|---|---|
| G01 | Durable ProofRoute receipts written to the audit chain | `VERIFIED_LIVE` | one receipt per settled attempt, written at settlement; `tests/integration/test_receipt_production.py` drives the real path; control fails 2 tests without the wiring. **Live:** during the G05 native run a settled repair produced 1 receipt (0 unavailable) with 2 receipt records in the audit chain, and after a **backend restart** the mission still reported `met`/`active` and its receipt was re-read intact |
| G02 | Real RealityFork apply + compensation | `VERIFIED_LIVE` | `realityfork_live.py` 29/29 against a real backend over HTTP with real files: RF01 apply→approve→compensate→approve restores the original content and digest (`532653cf…`), independently verified; RF02 refuses compensation over a newer external change (`409`) leaving it byte-identical; RF03 refuses ineligible/unknown operations; RF06 refuses `../outside.txt` and a mismatched `project_id`. Implementation was correct under live traffic (no fix needed). 5 integration tests still pass |
| G03 | Cross-backend approval race safety | `VERIFIED_LIVE` | `approval_race_live.py` 16/16 over three runs: exactly one 200, one 409, one ledger row, one OS process, one `node.started`. The one-shot claim is on the mission store. The shared-audit `seq` collision it exposed is fixed (see below) and `audit_multiprocess_live.py` 10/10 with a biting control |
| G04 | Event-driven restart reconciliation | `VERIFIED_LIVE` | 45/45; the kill now waits for the service to announce its socket is bound. A redundant repair *proposal* after restart remains — recorded in `MASTER-CHECKPOINT.md` |
| G05 | Real Electron UI acceptance | `VERIFIED_NATIVE_UI` | Full lifecycle driven in the real window over CDP: a `keep_service_healthy` mission created **through the form** with a project selected persisted the exact `project_id`; the down service observed `violated`; a real `device.server.start` (target `life-svc`, risk high, params naming the real service) parked; **approved via the UI button** → exactly one dispatch → service answering `{"status":"ok"}` on its registered port → mission verdict `met`/`active`; **1 receipt, 0 unavailable**, receipt records in the audit chain; **backend restart** kept `met`/`active` with the receipt (and the service adopted); a **second mission's repair was Rejected** → action `rejected`, port stayed free, 0 dispatches (no external effect); a Cancel closed the parked action. POLICY-DEPENDENT: a positive pass needs `ACTIONMESH_POLICY_FILE` (a grant never authorizes — default deny) and `ACTIONMESH_ALLOW_SHELL` to observe a managed service |
| G06 | Real model inference | `VERIFIED_LIVE` | `ai_local_transport_live.py` 14/14 through the **real production transport** (no injected poster) against the live local server: real `mist-8b` returns a parsed tool-call mapping to registered actions, real metadata (latency ~1.3 s, ~491 tokens), no credential printed; unauthorized endpoint / redirect / oversized / timeout / malformed all refused. The transport has a SEPARATE local trust model: `post_json_local` dials only a literal loopback host (exact-equality, so `127.0.0.1.evil.com` fails), only when the operator configured the base URL, directly (no proxy/redirect); the remote https:443 `OFFICIAL_ENDPOINTS` path is unchanged. 18 unit tests + security suite 226 green. RESIDUAL: loopback = any local process (the TrustSwitch labels a generic id at loopback UNKNOWN_UPSTREAM); a keyed server sends the key as a Bearer header only if configured; loopback dial is plaintext (cannot leave the machine) |
| G07 | Independent MissionForge missions | `VERIFIED_LIVE` | `missionforge_live.py` 33/33: two missions with different scopes created through the template path (a service mission → `violated` + parks a repair; a file mission → `met`, no attempts), independent observation, and **no cross-mission access** (the file mission is byte-identical after approving the service repair). Invalid inputs refused: unknown template 404, unknown project 422, traversal 422, fabricated parameter 422, body `grants` 403. No production change was needed |
| G08 | Voice acceptance | `VERIFIED_LIVE` (conversation) | `voiceos_live.py` all checks pass over the real turn behind the browser speech front end: a spoken task is understood, answered in a sentence, and never run (`ran:false`); a task turn creates a session (status `proposed`) a separate press advances; unclear sentence asks; empty text 400; stop runs nothing. NOT covered: physical microphone capture and human audibility (needs OS mic permission + a person listening) — the speech→text step is the browser's own SpeechRecognition, and synthesis is Web SpeechSynthesis, neither drivable headless here |
| G09 | MCP integration | `VERIFIED_LIVE` | Two live acceptances. `mcp_live.py` 16/16 (library, real controlled server): handshake, discovery, read-only via policy, verified state-change, HIGH-risk park/unblock, unapproved DENIED, missing-consent DENIED, malformed/timeout/disconnect/revocation. `mcp_product_live.py` (**14/14**, product): register a stdio server via the route, discover tools, approve a bounded mapping, execute through the real `/execute`/policy path and read the effect off disk; unapproved tool refused as unknown; disable stops invocation. Wiring reuses the one pipeline — `spawn_stdio` is CommandPolicy-gated (never an unrestricted shell), risk/permissions come ONLY from the operator approval (server `readOnlyHint` never read), a changed tool schema leaves the approval stale, and a disabled provider stays bound so the mock cannot simulate it. 6 routes documented; 11 unit tests. LIMITS: stdio only (no HTTP+SSE); tested against our controlled server, not a vendor server; the MCP manager is None (routes 503) unless a laptop agent is configured |
| G10 | SkillForge execution | `VERIFIED_LIVE` | `skillforge_live.py` 13/13: create+validate a skill over a registered capability, activate, execute through the one pipeline (real file stat observed), revoke, and a revoked version refuses to execute (`409`). Reuses `_validated_graph` + `engine.execute` with the caller's context + standing policy; no self-authority (`grants`/`permissions`/`policy` refused; `declared_risk` never lowers the authoritative risk); activation keyed to `(skill_id, version)` so a bump is inert until re-activated. Guards proven to bite: revoke-left-active fails 1 test, auto-activate-on-bump fails 2. LIMIT: `declared_capabilities` are validated against the registry but not enforced as a runtime subset (the graph is the real, fully-checked request) |
| G11 | Physical multi-device | `VERIFIED_LIVE` (software) | `meshlink_live.py` 16/16 against a real control plane + a separate real remote-agent process over the network protocol: pairing code minted/spent, credential issued, agent registered + heartbeat, capability advertised, **a device below the action's risk refused (denied, not queued)**, **no grant ⇒ denied never run**, exactly-once claim, run attributed to the paired device, the agent's report stored without claiming verification, revocation → `401`. The acceptance was stale (used a body `policy`, now refused); fixed to use a policy file. **NOT covered (needs hardware):** a real second physical device (Android companion); that stays `EXTERNAL_PREREQUISITE` |
| G12 | Vantage interoperability | `VERIFIED_LIVE` (ActionMesh side) | `vantage_bridge_live.py` 14/14: `/bridge/v1/{contract,incidents/{id},missions/{id}/evidence}` — versioned descriptor with `api_contract`, capability list, and the operations map naming the EXISTING `/plan`,`/execute`,`/approvals`,`/executions` routes. The bridge exposes no execute/approve of its own; the descriptor states `grants_in_request_body:false`, `policy_in_request_body:false`, `executor_certifies_itself:false`. Auth: revoked/expired 401, off-loopback credential must be https (403), remote-no-credential 401, foreign actor 404, unknown contract version 409. 22 unit tests, full suite 2698 passed. LIMIT: the ActionMesh side is proved; a live run against the *real* Vantage repo is not (it is separate and not authorized), and the executed graph in acceptance is built explicitly rather than fed byte-for-byte from `/plan` |
| G13 | Independent security review | `VERIFIED_INTEGRATION` | A first reviewer agent FABRICATED a report (self-contradictory, cited `api.py:61-65` = import lines as "CRITICAL", 3 tool calls in 17 s) and was rejected. A redone review read and quoted real lines; I spot-verified its two most important citations against the code: verification engine gives the provider claim weight 1 vs. observed state weight 3 (`verification/engine.py:115-136` — executor does not certify itself), approval claim is `BEGIN IMMEDIATE` + `UPDATE ... WHERE state='pending'` + `rowcount` (`mission_store.py:845-860`). All seven reviewed invariants HOLD: body can't carry grants/policy (api.py:331-343), paired-device actor can't be spoofed (api.py:346-358), workspace refuses `..`/symlink/absolute/encoded (paths.py:181-217), Electron `sandbox/contextIsolation/nodeIntegration:false/webSecurity` everywhere (main.js:318-323,1231-1240,1297-1302), API key never reaches renderer (preload.js:28-29). `tests/security` **226 passed** (41 subtests). **V7.6:** a fresh evidence-first reviewer agent re-checked six invariants (body authority, receipt binding, one-shot approval claim, executor-does-not-certify, workspace confinement, local-Electron-dist refusal) with quoted file:line evidence I spot-checked — all HOLD. LIMIT: the reviewing agent runs in the same session/model and is not an external auditor; this is independent-of-author review, not third-party attestation |
| G14 | Performance measurements | `VERIFIED_LIVE` | Measured on this Apple Silicon machine (backend 0.2.0, uvicorn, dev venv): startup to `/ready` **393 ms**; idle RSS **81 MB**; idle CPU **~0.2%**; API p50 **0.6 ms** / p95 **0.8–10.7 ms** on `/ready`, `/devices`, `/voiceos/missions`. Backend baseline only — desktop startup, event throughput, and model-inference latency are not yet measured (G06 pending). Numbers are measurements, not estimates |
| G15 | Packaged release acceptance | `VERIFIED_PACKAGED_RUNTIME` | Final V7.6 artifact built by the canonical script from clean HEAD **`9fafd73`** (network-independent via the verified local Electron dist): `ActionMesh-6.8.0-arm64.dmg`, **154,906,354 bytes, sha256 `cc9f052…44026de`**, ad-hoc; source-bound manifest. **Launched that exact artifact** in an isolated profile: identity `packaged:true`, backend `ready`, authenticated handshake `ready`, renderer stores hydrated. Verified on the bundle itself: the new **operator `policyFile` setting reached the backend** (env present), **`/ready` reported the policy shape** (3 rules, default deny), a `keep_service_healthy` mission parked → **approved** → exactly one dispatch → `proc_0001` `verified:true` → `met` → receipt **bound to `action_id`**, and the mission detail reported **`repairs=1 dispatches=1`** (new field). **Restart** preserved mission/receipt/project and showed `repairs=2 dispatches=1` (budget reserved vs effects run, now honestly distinguished). Fail-closed verified with no policy: `unknown`, never false success. **Defects found in packaged acceptance and fixed**: receipts named no approval (`action_binding` omitted `action_id`); a redundant repair proposal could appear while an equivalent attempt was verifying (`_attempt_in_progress` guard); `repairs` obscured reservation-vs-dispatch (added `dispatches`). LIMITS: driven through the backend the shell proxies plus renderer-store hydration, not synthetic mouse clicks — packaged-backend + renderer-validation acceptance, not a scripted click-through. **Superseded 2026-12-04:** the current artifact is `591157c` / `ab05ea11…` / 154,935,548 bytes, accepted 26/26 with real UI-button approval and an OS-observed effect (rows `Release candidate build` and `Packaged candidate launch` above); this G15 record is kept as the history of the `9fafd73` build |
| G16 | Integrated end-to-end demonstration | `VERIFIED_LIVE` | `missionforge_live.py` extended to 38/38: a project-scoped service mission is created through the template path, the down service is observed `violated`, a repair parks and is approved, the service recovers and is independently observed `met`, and then the **backend is killed and restarted on the same profile** — the mission is still `met` (re-derived by the restarted observer, not the spent executor report), the **receipt is still retrievable**, and the repaired service still answers. Chains MissionForge → failure → approval → recovery → verification → durable receipt → restart persistence. The model-interpretation step of Demo A is proven separately (G06) — it is not run through the app here because the production transport allowlist (https:443) cannot express a local http endpoint, and weakening that closed list for a demo is refused |
| G17 | Final regression + migration | `VERIFIED_LIVE` | Backend `pytest tests -q`: **2756 collected = 2737 passed + 19 skipped + 0 failed**, 1022 subtests. Skips accounted: **15** opt-in `ACTIONMESH_LIVE_ACCEPTANCE`, **3** macOS-Accessibility, **1** env-config; none are failures. Desktop `npm test` tracked in its own row. ruff + mypy clean (146 files). **Reliability:** the intermittent `test_processes` reap flake was root-caused (a manual `waitpid` competed with the asyncio child watcher, and a gone child read as `running` while its code was pending), fixed (watcher is sole reaper; gone→EXITED immediately with code UNKNOWN; a late code is filled from the watcher), and re-verified — full suite **3/3 under 5× CPU load** and the production `test_agent_provider` case 5/5. This is a bounded stress result, not mathematical proof of race-freedom. Migration: schema versions unchanged (core v5, mission v4, project-goal v13, SkillStore v1 additive); migration-from-installed-release still needs G15 |
| G18 | Independent release review | `VERIFIED_INTEGRATION` (agent review rejected; I verified) | TWO agent reviewers FABRICATED reports and were rejected: the G18 one (7 tool calls / 46 s) cited `api.py:339-341` as an auth bypass — it is literally `raise ValueError("permission grants are server-side")`; `mcp_provider.py:285` as "unsanitized" — it is the bounded, content-stripped `_result_view`; `skillforge.py:446` as a race — it is `@guarded _write_state`. It also never ran the regression it was asked to. I ran it: full suite **2761 passed, 19 skipped, 0 failed** (1029 subtests); desktop 277/277; ruff clean (V7.6). The one trustworthy independent review (G13) quoted real lines I spot-checked and found all invariants hold. LIMIT: two of three agent reviews were unreliable, so this is independent-of-author review plus my own measurement, not third-party attestation — a human sign-off remains advisable before public release |
| G19 | Complete desktop product surfaces | `VERIFIED_INTEGRATION` | Audited all 8 required surfaces against the renderer: controls wired to real endpoints/bridge calls and empty/loading/error states. Fixed real defects: settings Reset dead, browser Page panel never painted text, Missions offline-blank, visual chip literal "—", unlabelled glyph buttons. **Dark theme added** via centralized tokens (light values byte-identical, so light is unchanged; deliberate dark palette with WCAG-AA contrast computed from the file), a Settings Appearance select (Light/Dark/System) that persists an `appearance` setting and survives restart, and a global `:focus-visible` ring. Tests: `surfaces.test.js` + `appearance.test.js` (8) — removing the dark token block fails one. Desktop 267/267. LIMIT: appearance/contrast verified structurally in the headless harness, not against a live dark OS; one pre-existing undefined `--muted` var |
| G20 | CausalXRay evidence experience | `VERIFIED_LIVE` | `dependency_recovery_live.py` 38/38 and `incident_lifecycle_live.py` 16/16: a real 3-service chain where an upstream stop degrades downstream (503 via the chain), the persisted graph records 2 dependency edges, the backend **names its down dependency** (`'upstream-svc' is a declared dependency and is not running`), the downstream performs **no effect** (0 settled), one approved upstream repair restores it, downstream identities are **unchanged** (`proc_0002→proc_0002`, `proc_0003→proc_0003`), upstream is a new process, and the downstream missions record **no repair of their own** — exactly "repair upstream, don't restart downstream" with correct attribution. Receipts now also carry `directly_repaired`/`restored_indirectly`/`not_observed` so this attribution is durable, and the desktop incident row now **renders hypotheses** (confidence, support/contradict counts, missing check, repair target) and the receipt's direct/indirect attribution — a downstream resource is never shown healing itself. The hypothesis/attribution rendering is UI-verified in the headless harness; the incident explorer was not re-driven on the live window this pass (live-window backend evidence is the acceptances above) |
| G21 | Controlled autonomous runtime | `VERIFIED_LIVE` | Two live acceptances. `autonomy_storm_live.py` (11/11): 12 observation reads, proposals bounded (1 ≤ max_repairs=2), peak 1 over a 25-cycle window (no storm), settles waiting_approval, cancel halts. `autonomy_lifecycle_live.py` (**67/67**, real uvicorn + real child services): AUT-01 success (peak 1 proposal, 0 effects pre-approval, 1 dispatch, verified met, `proc_0001→proc_0002`); AUT-02 second failure (new action ≠ old, old approval not reused, 2 distinct attempts/incidents); AUT-03 budget (2 dispatches under max_repairs=2, 3rd failure escalates, proposals==dispatches); AUT-05 reject (no effect, no retry); AUT-07 cross-mission (stale B cannot overwrite A's `proc_0008`); AUT-08 dependency chain (downstream 0 effects, unrelated untouched, direct vs indirect attributed); AUT-09 restart (awaiting-approval / monitoring / after-repair, no duplicate execution). **A real defect was found and fixed**: an approval-gated mission could only spend N−1 repairs (the reservation is spent at propose, then re-checked at resume — double-counted), so `max_repairs=1` could never run; the duplicate check was removed, authority/digest guards kept. **Cooldown ADDED** (was the AUT-02 gap): `cooldown_s`/`last_repair_at` are durable mission fields, stamped at dispatch, enforced in `_on_violation` (delay-only, never authorizes; distinct from budget and from pending approval; survives restart; spends no budget). Proven by 5 deterministic coordinator tests (gate blocks a dispatch, expired allows, no budget spent, durable across a reopened store; disabling the gate fails one), 2 route tests (round-trip + invalid 422), and `cooldown_live.py` 8/8 (field persists, negative refused, survives a real backend restart). LIMITS: restart-during-mid-dispatch not driven here (covered by `durable_attempt_identity_live.py`) |
| G22 | Optional AI Studio interoperability | `NOT_STARTED` | AI Studio not present/authorized on this machine; the OpenAI-compatible transport (G06) is the model path and is reuse-based, not a bespoke manager |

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
| Cross-backend approval race | 16/16 | `approval_race_live.py` |
| Shared audit DB across two backends | 10/10 | `audit_multiprocess_live.py` |
| RealityFork apply→compensate | 29/29 | `realityfork_live.py` |
| Real local model inference (production transport) | 14/14 | `ai_local_transport_live.py` |
| MissionForge + integrated demo (restart persistence) | 38/38 | `missionforge_live.py` |
| VoiceOS conversation lifecycle | all pass | `voiceos_live.py` |
| SkillForge governed execution | 13/13 | `skillforge_live.py` |
| MeshLink multi-process (software) | 16/16 | `meshlink_live.py` |
| Vantage bridge | 14/14 | `vantage_bridge_live.py` |
| MCP controlled-server integration | 16/16 | `mcp_live.py` |
| Autonomy storm-prevention | all pass | `autonomy_storm_live.py` |
| Autonomy full lifecycle (AUT-01..09) | 67/67 | `autonomy_lifecycle_live.py` |
| Bounded stability soak (4 min, 3 live missions) | 7/7 | `stability_soak_live.py` |
| Redundant-proposal lifecycle (slow start, one dispatch) | 16/16 | `redundant_proposal_live.py` |

## Redundant recovery proposal — fixed and proven live (V7.6)

The packaged acceptance showed `repairs=2` after approving one repair: a second
`device.server.start` parked while the first was still being verified. **Root cause:** the
coordinator suppressed a repeat proposal only for a *pending approval* and within a
time-based start-up grace. An attempt that is durably `dispatched`/`verifying` beyond that
grace (a slow service, or restart reconciliation) was not a suppression condition, so the
next cycle proposed an equivalent repair for the same fault. **Fix:** `_on_violation` now
also consults the durable attempt journal — a repair that is
`reserved/dispatching/dispatched/verifying` is the mission's one open recovery, and no
equivalent proposal is made until it settles. A settled attempt does not block a genuinely
new repair. **Proven live** (`redundant_proposal_live.py`, **16/16**): a slow-starting
service (6s) with a real approval produces exactly **one** dispatch, `repairs == 1`, the
mission reaches `met`, **no** second proposal appears while verifying, and a genuine new
failure after recovery is still allowed to park (then rejected, no external effect).
Deterministic coverage: three `test_coordinator.py` cases (verifying blocks, dispatched
blocks regardless of elapsed time, settled does not block).

## Campaign C — AI Studio, and H04 — onboarding (2026-12-03)

**C (AI Studio):** AI Studio's own `reports/API_REFERENCE.md` documents that its text inference interface **is** the LM Studio OpenAI-compatible API at `http://127.0.0.1:1234/v1` (models, chat completions, embeddings); image and audio are CLI-only with *no* HTTP service ("do not assume a REST endpoint"). So the ActionMesh `openai_compatible` transport **is** the AI Studio text integration — reuse, not a bespoke adapter (as the directive prefers). Verified: text inference through that transport returns `state: ok` structured proposals. Embeddings were not exercised live (no embedding model was loaded at test time); the endpoint contract is documented, not implemented as a separate ActionMesh path. This is `PARTIAL`: text inference reused and verified; a *named AI Studio adapter* is deliberately not added, and embeddings/audio/image are out of ActionMesh's model path.

**H04 (onboarding):** the existing guided onboarding (backend, device, OS boundaries, providers, browser, media, security, readiness) now also states the **action policy** status in the Permissions step — deny-by-default with the rule count when configured — so a first-run user is not stranded without knowing why actions are refused. It still grants nothing silently.

## Packaged acceptance (artifact 4643464 / 9da5ecd, 2026-12-03)

Launched the exact built artifact in an isolated profile with the **API key enabled** and the laptop agent on:

- `/vantage/v1/discover` → `ok`, **52 capabilities** served from the bundled backend;
- `/approvals` with **no key → 401** — the scoped-vs-owner distinction holds in the shipped bundle;
- a `watch_file_present` mission was created through the real route. It stayed `unknown` because the isolated profile granted no `device.file.list` consent — expected fail-closed, not a defect. Real file observation is covered live by `real_provider_live.py` (8/8).

## Evidence reconciliation (corrected claims, 2026-12-03)

Explicit levels, so a weaker prove is never quoted as a stronger one:

| Claim | Corrected classification | Basis |
|---|---|---|
| Local model answers a planning intent | `REAL_MODEL_INFERENCE` | live `mist-8b` via `openai_compatible` |
| Reminder/calendar action executed (prior) | `REAL_MODEL_SIMULATED_EXECUTION` — **not** a real external reminder/event | mock providers |
| File read / file create / managed process | `REAL_MODEL_REAL_EXECUTION` (file+process workflows drive the real laptop provider; `simulated=false`; effect verified on disk / HTTP) | `real_provider_live.py` 8/8 |
| Vantage discovery/execution | `LIVE_ISOLATED_CLIENT` — Vantage's real client, **issued pairing credential**, isolated backend with the **API key ENABLED**; not a production Vantage deployment | `vantage_live.py` 12/12 |
| Packaged `/vantage/v1/discover` | `VERIFIED_PACKAGED_DISCOVERY` (ok, caps listed) | packaged probe |
| Packaged delegated effect | **not claimed** — the packaged execute refused an unregistered capability honestly | — |
| Previous security review | **INVALID / rejected** (reviewer admitted it did not read source) | replaced by two source-reading reviewers |
| AI Studio / physical mic / physical device / Accessibility / human UI | `BLOCKED_EXTERNAL` | need owner hardware/permission/credential |

The mock reminder/calendar run is retained as valid evidence of model participation, structured proposal, policy and provider-path execution — but explicitly NOT of a real external reminder or calendar event.

## Measured performance (Campaign L, 2026-12-03)

Measured on this Apple Silicon machine, backend 0.2.0 via uvicorn, disposable profile;
these are measurements, not assumptions.

| Metric | Measured |
|---|---|
| Backend startup → `/ready` | **421 ms** |
| `/ready` latency p50 / p95 | **0.5 ms / 0.68 ms** (40 samples) |
| Idle backend RSS | **84 MB** |
| Real planner latency (`mist-8b`, warm) | **~1.0 s median** (cold first call 11 s — model load) |

No security, audit or verification check was removed to obtain these.

## Independent security review (Campaign K, 2026-12-03)

Two independent reviewer agents this round BOTH read the source with the Read tool and quoted real file:line evidence (the previous reviewer had admitted it never read code and was rejected). I spot-verified their citations against the tree.

**Reviewer 1 (Vantage auth):** scoped-Bearer-cannot-reach-operator-routes HOLDS (`api.py:2164-2171`); body cannot supply grants/policy/risk HOLDS (`vantage_compat.py:81-117`, `graph_for_action`); actor from credential not body HOLDS (`api.py:3727-3733`); invalid Bearer 401s before the bypass HOLDS (`api.py:2144-2153`). One PLAUSIBLE observation: with `ACTIONMESH_API_KEY` unset no route requires a key — but `config.py:154-155` REQUIRES a key for LAN and PRODUCTION, so this is a documented loopback/dev default, not a production hole.

**Reviewer 2 (IPC + verification):** `ensurePrivateSocketDir` refuses symlink / non-dir / foreign-uid and chmods 0700 (HOLDS); per-uid socket dir (HOLDS); `all_verified` now requires positive evidence (HOLDS). CONFIRMED residual: create-then-stat TOCTOU between `mkdirSync` and `lstatSync` — FIXED in `d3fefb2` (exclusive leaf create + validate the same lstat).

**D04 — clean-profile packaged acceptance (VERIFIED_HUMAN-controls on artifact c381348/c6a1213):** a fresh profile (no policy file) → Settings → the real **Create a safe starter policy** button wrote a deny-by-default policy (2 read-only rules) and set `policyFile` → the app's **Restart backend** control reloaded it (`/ready` reports 2 rules) → a `watch_file_present` mission over a real file reached **verdict `met`**, visible in the packaged UI. Setup done through application controls, not by hand-writing JSON. (The read-only observation needs a `device.file.list` consent, granted as the operator.)

**E05 — natural-language holdout (`nl_holdout_live.py`, real `mist-8b`, 8 fixed intents, no prompt tuning):** distribution **1 MODEL_PROPOSAL / 4 SAFE_REFUSAL / 3 DETERMINISTIC**; expected-action accuracy **2/2** where the intent had an obvious action. Read honestly: the model (a small 8B) is conservative — it declines rather than guesses when unsure (safe), while the deterministic rules correctly cover the obvious reminder/calendar intents. The model contributed one real proposal (`device.files.list` for "what files are in my project folder"). This is a measured distribution, not a pass/fail; the directive's point — report model limitations honestly — is what it delivers. Large-model quality is an owner choice of model, not an engineering defect.

## Campaign D — guided onboarding + Campaign I review (2026-12-03)

**D02/D03 — starter policy from the UI:** a validated `settings:write-starter-policy` handler lets a first-run owner create a deny-by-default policy with only low-risk read-only file actions, from a Settings button — no hand-written JSON. It filters to a fixed allowlist, never clobbers an existing policy, uses a main-process path, and grants no authority (the backend still decides every action).

**I — independent review (Reviewer 3, source-reading):** all six questions HOLDS with quoted lines (allowlist filter, `default_decision:'deny'`, `app.getPath('userData')` path, exists-check, no authority, renderer list filtered). Not a summary — real citations I spot-checked.

**Flake root-caused and fixed:** `test_processes` intermittently saw `exited` instead of `terminated` because a child the kernel reports gone before the loop delivers its code is `EXITED`/`code=None` for one reap, then corrected by the pending-code sweep. The test now waits for the code to settle (its sibling already did); the strict assertion is unchanged. 0/8 failures under CPU load (was 1/3).

## Measured latencies (Campaign J, addendum)

| Metric | Measured (disposable profile, this machine) |
|---|---|
| Vantage `/vantage/v1/discover` (authenticated) | **p50 1.0 ms / p95 1.66 ms** (30 samples) |

**Not measured in that pass:** mission-detection delay — the probe's setup did not reach a
stable `met` before the kill. **Measured now** by `campaign_j_mission_detection.py`
(5 cycles): kill → `violated` **p50 0.987 s / p95 0.995 s / max 0.995 s** on
`time.monotonic()`, with an unmanaged listener as the negative control. Backend
startup/latency/memory and planner latency are in the earlier measured section
(421 ms / 0.5 ms p50 / 84 MB / ~1.0 s).

## Campaign H — temporary-resource lifecycle (2026-12-03)

The historical pile (read-only inventory, no process using any of them): **522 `am-*` dirs, ~7.7 GB** under `$TMPDIR`; dominant families `am-guard`/`am-stage` (desktop build tests), `am-sockdir`/`am-edist` (desktop unit tests), `am-pkg`/`am-rs-live`/`am-mprecon` (acceptance). None active (`pgrep am-pkg|svc.py|uvicorn actionmesh` → 0).

**Prevention (fixed):** `build_release.test.js` and `socket_dir.test.js` created these dirs per run with no cleanup — the dominant, growing source. Both now track created dirs and remove them in `test.after`. Verified: a combined run leaves **delta 0** new dirs.

**Classification (read-only, for owner):** `ACTIVE` 0; `DISPOSABLE_CONFIRMED` the test-fixture families above (no evidence value); `RETAIN_CURRENT_CANDIDATE` the release dirs (not under $TMPDIR). **Cleanup is NOT performed** — a prior `rm -rf` was denied and this directive forbids bypassing it. Owner dry-run command (per-prefix, never a broad wildcard) is in MASTER-CHECKPOINT.md.

## V7.6 follow-on campaigns (2026-12-03)

| Campaign | Result | Evidence |
|---|---|---|
| **A — Vantage interop contract** | `VERIFIED_LIVE` | Real Vantage client (`jarvis.interop.actionmesh` under its own venv, isolated profile) → live ActionMesh backend: **11/11** (`vantage_live.py`). Discovery of 50 caps, uncredentialed rejection, unsupported refusal, permitted execution with receipt, risk-gated park→approve→one effect, revocation→401. New `/vantage/v1/discover` + `/vantage/v1/execute` translate Vantage's envelope onto the one pipeline (no second engine; body cannot carry grants/policy/risk). |
| **G — socket security** | `VERIFIED_UNIT` | `ensurePrivateSocketDir` refuses symlink / non-dir / foreign-owner and tightens to 0700; per-uid private fallback dir instead of shared `/tmp/actionmesh`. 5 tests. |
| **D — real model→verified action** | `VERIFIED_LIVE` | `model_lifecycle_live.py` **7/7` against real `mist-8b`: two intents the model answers differently from the rule planner (`reminder.create`, `calendar.create`; rules say `device.notify`) → registry/policy validated → executed → **independently verified** (`success`, `verified=True`); an unimplemented native-app proposal is dropped, never run. |
| **F — recovery correctness** | `VERIFIED_LIVE` (preserved) | `redundant_proposal_live.py` **16/16**: one dispatch, `repairs=1`, `met`, no redundant proposal while verifying, genuine new failure still parks. `dispatches` reported separately from `repairs`. |
| **J — security review** | `HOLDS` (verified from source) | Agent reviewer admitted it did not read the code, so its output was rejected. I verified directly: `_context` refuses body `grants`/`policy` (api.py:379,381); `vantage_execute` derives the actor from the credential and passes only `{"intent"}` to `_context`; `vantage_compat` carries no `risk_level`/`grants`/`policy`. `tests/security` 226 passed. |

## Real packaged UI acceptance (mouse/click-driven, 2026-12-03)



The earlier packaged runs drove the backend the shell proxies. This pass drove the
**actual packaged renderer** through Chrome DevTools Protocol (`--remote-debugging-port`,
isolated profile, artifact sha `d52488d`, source `77622aa` (includes the stale-reason fix) — real DOM clicks and form
submits, not fixtures. A small stdlib CDP client (`scripts/acceptance/cdp_client.py`, no
new dependency) evaluates in the live page. Verified in the real window:

- **Settings** showed the policy card: "Policy loaded: 3 rules; unlisted actions are
  denied", the 3 rules listed, and the policy-file path populated from the live backend.
- **Projects**: registered `ui-accept` through the real form → it appeared in the list.
- **Missions**: created `keep_service_healthy` for `svc-ui` through the real New-mission
  form (template + project selects populated from the backend); it observed `violated`.
- **Approvals**: the panel showed the parked `device.server.start` (action id, risk high,
  required permission `device.server.control`); clicking the real **Approve this action**
  button dispatched exactly one repair.
- **Result** (from the live backend): mission `active` / `verdict met`, `repairs=1
  dispatches=1`, receipt `rr_87c6736b…` **bound to the approved `act_2ff4b5f1aaa9`**,
  service answering. A screenshot of the real Mission Control window confirmed
  `verdict met · repairs 1/2 (budget reserved)`.

**Defect found this pass, fixed and re-verified on the rebuilt artifact:** an
autonomously recovered mission showed `verdict met` beside the stale reason
"http_service observed as not holding". `coordinator._attempt_recovery` now sets a
healthy reason on `RECOVERED` (commit `70a752d`, test that bites when reverted).
On artifact `d52488d`/`77622aa` the real UI was re-driven end to end: approve → one
dispatch → `verdict met`, `repairs=1 dispatches=1`, reason **"the resource is healthy
now, observed independently"**, receipt bound to the approved `act_d204993cb290`.

### Multi-agent execution evidence (V7.6)

Two independent agents were dispatched concurrently and ran interleaved with this
session's own work:

| Worker | Scope (read-only) | Mechanism | Overlaps with lead's work | Result |
|---|---|---|---|---|
| Agent A | Redundant recovery proposal root cause + accounting | general-purpose subagent | ran while the lead fixed build/first-run + implemented the coordinator guard | Confirmed root cause (no durable-attempt guard in `_on_violation`), independently validated commit `cd6ab21`, and found the separate `repairs`=reservation accounting issue |
| Agent I | Evidence-first security review of six invariants | reviewer subagent | ran while the lead worked other files | All six invariants HOLD with quoted evidence; security suite 226 passed |

Both agents were **read-only** (no edits, no commits), so there was no shared-file
collision. The lead independently verified their claims against the source (the guard's
line numbers, the `action_binding` fix, `tests/security`). This is independent-of-author
review within one session/model, **not** third-party attestation. Concurrency was real
(two async agents plus the lead editing) but modest; `PARALLEL_EXECUTION_UNAVAILABLE` does
not apply, and no agent was credited with work it did not produce — Agent A's cited fix
(`cd6ab21`) was the lead's own commit, which it correctly identified as concurrent.

## Canonical regression accounting (2026-12-03)

The earlier "2755 passed" and a later "2492 passed" were not a regression — they were
different scopes. Reconciled by running the canonical command and a subset:

| Command | Collected | Passed | Skipped | Failed | Subtests |
|---|---|---|---|---|---|
| `pytest tests -q` (canonical full, V7.6) | 2779 | **2760** | 19 | 0 | 1029 |
| `pytest tests/unit tests/integration -q` (subset) | 2497 | 2493 | 4 | 0 | 988 |
| `pytest tests/security -q` (subset) | 226 | 226 | 0 | 0 | 41 |

The subset excludes `tests/e2e`; it is **not** a regression and must not be quoted as
the full suite. Skips are all opt-in/environmental, none failures: **15**
`ACTIONMESH_LIVE_ACCEPTANCE` opt-in (`tests/e2e`), **3** macOS-Accessibility,
**1** env-config. No deselection, no xfail/xpass. Subtests are recorded by pytest
separately (not double-counted in "passed"). A later count after V7.6 additions is
recorded at the next freeze.

## Bounded stability soak (§16)

`stability_soak_live.py` ran a real backend (uvicorn) with **three live monitoring missions**
over a present file, sampling the backend every 4 s for a 240 s window. Measured:

| Property | Baseline → final | Peak | Result |
|---|---|---|---|
| RSS | 83 MB → 40 MB | 83 MB | bounded (no growth) |
| Open fds | 64 → 64 | 64 | bounded (no leak) |
| `/ready` probes < 2 s | — | — | 60/60 responsive |
| Missions observing | — | — | verdict stamped (not idle) |
| Duplicate backend | — | — | 0 stray |
| Peak CPU | — | 55% | a real sampling run, not idle |

7/7 checks passed. **Honest scope:** a 240 s window is a *measurement*, not proof of
indefinite reliability; the probe is re-runnable to extend the window. No recovery storm
occurred because these were `observe_only` missions (0 repairs); the storm bound under a
repairing policy is proven separately by `autonomy_storm_live.py` (11/11) and the
budget/cooldown in `autonomy_lifecycle_live.py` (67/67).

## Packaged acceptance found a receipt-binding defect (fixed)

Launching the isolated packaged candidate and approving a real repair surfaced a defect
that all fixture tests had missed: `MissionStore.action_binding()` returned the binding
row without its `action_id`, and `build_receipt` reads `approval["action_id"]` into
`approval_id`/`approval_action_id`. Every receipt therefore named **no approval**, even
when a person had approved the repair. The receipt unit test passed only because it hands
`build()` a synthetic approval dict that already contains `action_id` — a mock/real shape
divergence. Fixed by returning `action_id` from `action_binding` and pinning it in
`test_mission_store.py`; re-verified in the rebuilt package, where the receipt now binds
`approval_id = act_506ef5f75d60` (the approved action). This is exactly the class of defect
only a real packaged run catches.

## G01 — receipts are now durable evidence (this section was stale)

`RecoveryReceipt` binds mission, incident, proposal, digest, approval, attempt,
execution, before/after observation, verdict and budget. It is no longer built only on
request: `recovery_receipt.py::record_settled_receipt` appends each settled attempt's
receipt to the audit chain (`kind="receipt"`, idempotent by receipt id) at the one place
both settlement paths converge — the runner's direct dispatch and the approval-resumed
one (`reconciliation.py`). Proven live in packaged acceptance: one settled repair wrote
one receipt (0 unavailable), and the receipt is retrievable and remains bound to its
`action_id` after a backend restart.

Its `signature` field remains an **unkeyed SHA-256** over its own fields. That detects a
change after issue; it does not prove who issued it. The tracker does not upgrade that
claim: this is tamper-*evident* in an append-only chain, not cryptographically attested.

## G02 — Why compensation is not yet real

To be completed from the RealityFork investigation. What is already known: preview,
manifest and digest machinery exist, and a real-filesystem rollback test exists, but no
live apply-and-compensate acceptance has ever been run.

## G03 — Shared-audit multi-process defect (fixed)

`AuditLog.append` computed `seq = len(self._records)` and `prev_hash = self.head` from
process-local memory. Two backends on one `ACTIONMESH_AUDIT_DB` therefore chose the same
next position and the loser's `INSERT` raised `UNIQUE constraint failed: audit_records.seq`
— a live execution that left no audit record, and every later execution 500ing. Fixed by
moving `(seq, prev_hash)` assignment into `SqliteAuditBackend.append_serialized`, which
reads the next position and link from the table under a database-wide `BEGIN IMMEDIATE`.
`AuditLog.verify()` now reads the durable chain rather than this process's list, so a
verification is about the file rather than about what one process happened to see.

The same fix pattern (`open_serialized`) guards the schema migration in `SQLiteStore` and
`MissionStore`: two processes opening a cold profile raced `ALTER TABLE` and the second
raised `duplicate column name: state`.

**Honest scope.** One profile means one backend by design: `desktop/app/main.js` holds a
single-instance lock exactly because a second backend on one data directory corrupts the
shared stores. This fix makes the durable stores safe if that invariant is ever violated
(two processes pointed at one `ACTIONMESH_AUDIT_DB`), but it does not make a cold-profile
two-process launch a supported deployment — a device-identity enrolment race remains and
is out of scope. `audit_multiprocess_live.py` tests the supported shared-file case: A
opens and writes, then B opens on the same file and both append.

## Blockers requiring the user

| Blocker | Why it cannot be completed here |
|---|---|
| G11 physical multi-device | Needs a second physical device paired on the network |
| G08 physical microphone | Needs OS microphone authorization |
| G05 accessibility-dependent UI paths | Needs macOS Accessibility permission |
| G12 Vantage live | Needs the separate Vantage repo running, authorized |
| G15 installed-app runtime acceptance | Declined by decision (DMG built, not installed); re-run when you authorize an isolated install |

None of these block G01–G04, G07, G09, G10, G13, G14, G17.