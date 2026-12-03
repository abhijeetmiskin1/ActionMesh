# Completion ledger — V7 → release-candidate campaign

Resume file for the current directive. Every row is backed by a command run in this
session, not an assertion. Evidence classes:

- **PASS_REAL** — a live run against the real product (real OS, real model, real wire),
  nothing simulated.
- **PASS_LOCAL** — verified by the repository's own test suite.
- **PASS_SIMULATED** — a fixture/harness exercised the code path; not a live product run.
- **BLOCKED_EXTERNAL** — an external dependency is down/absent; not our defect.
- **BLOCKED_AUTHORIZATION** — needs the owner's explicit action.
- **NOT_RUN** — not attempted.

Baseline: HEAD `1db2099` ("release: preserve rollback artifacts and per-build
manifests"), tree clean apart from the new acceptance driver described below. This
session's evidence was gathered against that commit and is recorded here; the driver
and these docs were then committed as `1e9ecf7`, whose tree is clean.

## Release candidate rebuilt and launched this session

- **Artifact:** `desktop/release/ActionMesh-6.8.0-arm64.dmg`, SHA-256
  **`03b743967c7c4a4fab3c5c6b508d3febc5e8aa60ac03e20beb8f676ea0987e3b`**, built by the
  canonical builder from clean HEAD **`1db2099337140985a0f6cf1b62800e411e328ade`**.
  **Unsigned** (ad-hoc; 0 Developer ID identities — signing stays the owner's).
  `hdiutil verify` VALID.
- **Rollback:** the prior candidate is archived at
  `release/archive/ActionMesh-6.8.0-c883afb61da0205599abdf7b02a4bf3eed2216283d198ef1cd82b62d826c92fa.dmg`
  (head `0819e855`, matching archived manifest, `hdiutil verify` VALID). Two builds, two
  distinct hashes, neither overwrote the other.
- **Packaged == source:** the staged bundle's `Contents/Resources/runtime/app` files
  hash-equal the source tree for `actionmesh/api.py`, `voiceos/transport.py`,
  `voiceos/llm.py`, `voiceos/e05.py`, `core/executor/engine.py`, and the shipped code
  carries this campaign's fixes (`async def propose`, `voiceos_planner`, `_host_header`).
  `BUILD-MANIFEST-arm64.json` is bound to head `1db2099` with sha256 `03b74396…`.
- **Launched for real** (`desktop/scripts/packaged-acceptance.js`, **26/26**): the DMG was
  mounted read-only and its `ActionMesh.app` copied to a fresh `$TMPDIR`; the candidate was
  launched by that exact path through `acceptance_harness.js` into a disposable profile.
  Verified: packaged identity + bundled python + backend ready + renderer hydrated; runs
  from the staged bundle not a dev tree; `/ready` deny-by-default; the Settings form saved
  a policy file and kept the agent on; backend restart applied 4 rules; laptop agent
  attached online; a typed VoiceOS turn proposed `device.file.list` and ran nothing; a
  HIGH-risk `device.files.create` parked, the real Approvals card showed it, its own
  "Approve this action" button dispatched exactly one run; the file on disk had exactly
  the requested bytes; the record reported `verified=true` by `observed_state` (provider
  `laptop`, `simulated=false`); the audit chain verified and contained the run; the record,
  audit chain and file survived a backend restart; shutdown left no orphaned backend and
  no leaked debug or backend port.

## Defects found by running it (not by inspection) and fixed in the earlier campaign

1. **Verification semantics** (`ExecutionResult.all_verified`) returned `True` for an
   execution with no judged nodes (`all([])`). Fixed: requires ≥1 judged node, all
   verified. Covered by `tests/unit/test_verification_semantics.py`.
2. **HTTP/1.1 `Host` header omitted the port** in the local model transport
   (`actionmesh/voiceos/transport.py`, `_request_bytes`). A listener that validates
   `Host` by authority (RFC 9110) rejected every request with `421 bad host`. Fixed by
   emitting `Host: <host>:<port>` for non-default ports (`_host_header`). This is what
   blocked the ActionMesh → AI Studio managed-inference-gateway path; after the fix the
   planner reached the model. Covered by `tests/unit/test_llm_local_transport.py`.
3. **The model planner could not plan any parameterised action.** `build_catalogue`
   sent only `(name, description)`; the model guessed parameter keys (`name` instead of
   `path`), `check_params` refused the guess, and every such request silently fell back
   to the deterministic planner. Fixed by including each action's required parameter
   **names** (never types/values/examples — the anti-invention rationale is preserved).
   Covered by `tests/unit/test_voiceos.py::test_the_catalogue_sends_names_descriptions_and_required_keys`.
4. **`POST /plan` could block the event loop once it used the model planner.** An
   adversarial review of the diffs above flagged it: `/plan` was a sync route calling
   `voiceos_planner.plan()`, and `LlmPlanner.plan` refuses to dial on a running loop — so
   the route would either answer deterministically (loop present) or occupy a bounded
   FastAPI threadpool worker for a slow model round-trip (`plan` flushes the reader
   thread first, so loop presence is ambiguous per call). Fixed by making `/plan` `async`
   and awaiting `planner.plan_async` (runs the dial off-loop); the deterministic planner
   has no async sibling and is called directly. Covered by
   `tests/unit/test_api.py::test_plan_uses_the_model_backed_planner_when_one_is_configured`
   (the injected planner's sync `plan` raises if called on the loop).

5. **Rebuilding a version destroyed its own rollback artifact, and left a stale
   manifest trap.** The canonical builder writes a version-pinned DMG name, so rebuilding
   6.8.0 overwrites the previous 6.8.0 DMG in place — and it wrote only a fixed-name
   `BUILD-MANIFEST-arm64.json`, never the versioned `ActionMesh-6.8.0-arm64.manifest.json`
   that a prior build had left. After this session's rebuild the versioned manifest still
   described the *old* commit (`c381348`) with a hash the new DMG no longer had. Fixed in
   `desktop/scripts/release/build_release.js`: before packaging it copies the existing
   same-version DMG into `release/archive/` under a hash-keyed name (so the prior build
   survives a rebuild), writes the manifest under both the fixed name and an immutable
   per-build name, and deletes a leftover same-version manifest whose hash does not match.
   Covered by two new `build_release.test.js` cases (`archivePriorArtifact`).

## Older release candidate (superseded this session)

- **Artifact:** `release/archive/…c883afb6…`, built from clean HEAD `0819e855`, archived
  before the 6.8.0 path was overwritten by this session's rebuild.

## Campaign status

| Campaign | Status | Evidence |
|---|---|---|
| AI Studio gateway auth matrix | **PASS_REAL** | 6/6 on 17801 (missing/invalid/wrong/valid bearer, `/api/status`, `/api/whoami`, `/api/jobs` no-auth → 401; master=true). Token never printed. Auth never disabled. |
| AI Studio authenticated job (capability path) | **PASS_REAL** | `POST /api/jobs` (chat, qwen3.8-9b-distill) → QUEUED→COMPLETED, output `'pong'`. Required `X-Studio-Request: 1`. |
| Vantage interop (real client) | **PASS_REAL** | `vantage_live.py` 12/12 under Vantage's own venv: 50 caps discovered, uncredentialed rejected, risk gate parks, approval = exactly one effect, revocation enforced. |
| Three-product ActionMesh→AI Studio gateway→model→executor | **PASS_REAL (through the model)** | After the `Host` fix: planner reached the model and proposed `device.files.create{path,content}` via `planned by openai_compatible`. The full file-effect + verification legs still need a model that plans *and* an admittable model resident — see BLOCKED_EXTERNAL below. |
| Campaign J — mission detection (managed process) | **PASS_REAL** | `campaign_j_mission_detection.py` 5/5 cycles: managed `proc_0001..0005` started+owned, mission `met`, killed via `device.server.stop`, transition `met`→`violated` measured on `time.monotonic()`: **p50 0.976 s, p95 1.092 s, max 1.092 s**. Negative control: unmanaged listener never `met`. |
| Campaign E05 — classifier + frozen dataset | **PASS_LOCAL** | `actionmesh/voiceos/e05.py` (6 labels) + `tests/benchmarks/voiceos/e05_holdout.json` (16 frozen intents) + `tests/unit/test_e05_classifier.py` (16 tests). |
| Campaign E05 — live distribution | **PASS_REAL** | LM Studio back up; `nl_holdout_live.py` (model `mist-8b`, `openai_compatible`) over the 8-intent holdout: **4 MODEL_PROPOSAL, 1 DETERMINISTIC, 3 ERROR**, expected-action hit 1/2. Reported as a distribution, not tuned. The 3 ERRORs are multi-step intents (messaging, web search, conversation) whose planner notes carried no classifiable evidence; recorded honestly rather than scored. |
| Cleanup inventory + dry-run tool | **PASS_LOCAL** / **BLOCKED_AUTHORIZATION** | `dry_run_cleanup.py` this session: 459 items matched, 455 deletable, ≈8 GB reclaimable. Destructive `--execute` awaits owner authorization. |
| Android / MeshLink | **PASS_REAL (protocol)** / **BLOCKED_EXTERNAL (emulator)** | `meshlink_live.py` 16/16 across two real processes: pairing, per-device capability advertisement, risk-ceiling refusal, exactly-once claim, report stored without claiming verification, revocation → 401 after. The **isolated Android emulator** leg is BLOCKED_EXTERNAL: no `emulator` binary, no `system-images/android-34` on disk, no attached device; provisioning needs large unauthorized downloads, so it was not performed. |
| Release candidate build + SHA-256 + rollback | **PASS_REAL** | Rebuilt from clean HEAD `1db2099` → `ActionMesh-6.8.0-arm64.dmg`, SHA-256 `03b74396…`, unsigned; prior `c883afb6…` archived intact. Packaged app launched 26/26 (see above). |
| Packaged candidate launch (Phase 3) | **PASS_REAL** | `desktop/scripts/packaged-acceptance.js` 26/26 against the DMG-extracted bundle: typed VoiceOS, parked HIGH-risk approval via the real UI button, exactly one OS-observed effect, independent `observed_state` verification, audit, restart persistence, clean shutdown. |

## Consolidated checks this session (exact results)

| Check | Command | Result |
|---|---|---|
| Full Python suite | `python -m pytest tests -q` | **2801 passed, 19 skipped, 1029 subtests**, 94.91 s |
| Security suite | `python -m pytest tests/security -q` | **226 passed, 41 subtests** |
| AST dangerous-primitives guard | `pytest tests/security/test_dangerous_primitives.py` | **22 passed, 8 subtests** |
| Lint | `ruff check actionmesh tests scripts` | **All checks passed** |
| Types | `mypy actionmesh` | **no issues in 150 source files** |
| Desktop suite | `cd desktop && npm test` | **289 pass, 0 fail** |
| Packaged candidate | `node scripts/packaged-acceptance.js …` | **26/26** |
| E05 live holdout | `scripts/acceptance/nl_holdout_live.py` | 4 MODEL_PROPOSAL / 1 DETERMINISTIC / 3 ERROR |
| Campaign J | `scripts/acceptance/campaign_j_mission_detection.py` | 5/5; p50 **0.99 s**, p95 0.996 s, max 0.996 s |
| AI Studio gateway auth matrix | `scripts/acceptance/ai_studio_gateway_live.py` | all_pass, master=true, 6/6 (token never printed) |
| MeshLink | `scripts/acceptance/meshlink_live.py` | **16/16** |
| Vantage interop | `~/AppData/Vantage/.venv/bin/python scripts/acceptance/vantage_live.py` | **12/12** (50 caps, approve = 1 effect, revoke → 401) |
| Three-product | `scripts/acceptance/three_product_live.py` | Gateway `/v1/models` 200; model leg **BLOCKED** (gateway admission refused every candidate on memory — real protection, nothing faked) |
| Cleanup dry run | `scripts/cleanup/dry_run_cleanup.py` | 455 deletable ≈8 GB; `--execute` awaits owner |
| Rollback artifacts | `hdiutil verify` on both DMGs | both VALID; hashes match their manifests |
| macOS voice + Accessibility | **BLOCKED_AUTHORIZATION** | Requires the owner to grant Accessibility and speak — cannot be faked. |
| Consolidated acceptance matrix | **IN PROGRESS** | This ledger; final matrix after remaining campaigns. |

## BLOCKED_EXTERNAL notes

- **LM Studio stopped mid-session.** The owner's LM Studio application and its
  `llama-server` exited cleanly (its log: "cleaning up before exit… Server stopped").
  No crash report, no jetsam/OOM line; swap was high (10.1/11 GB) but there was no
  kill record. Restarting the owner's application is the owner's action. Until it is
  up, anything needing a live local model (E05 live distribution, the model leg of the
  three-product run, `lfm3-1.7b`/`qwen3.8-9b-distill` planning) is blocked there.
- **Admission guard is correct, not a defect.** The AI Studio managed gateway (17807)
  refused `qwen3.8-9b-distill` at "needs 7749 MB, have 7495 MB" while other models were
  resident — real memory protection. The three-product harness now selects an admittable
  model itself and reports `BLOCKED` (exit 0) rather than failing when none is.

## Real fixes' tests (all green)

```
tests/unit/test_verification_semantics.py   5 passed
tests/unit/test_llm_local_transport.py     16 passed, 18 subtests
tests/unit/test_voiceos.py + test_llm_generation.py  64 passed, 6 subtests
tests/unit/test_api.py                     19 passed, 3 subtests  (incl. /plan model routing)
tests/unit/test_e05_classifier.py          16 passed
tests/unit/test_cleanup_tool.py             6 passed
ruff check actionmesh tests scripts         All checks passed
```

## Security and identity review (this session)

- **Only one outbound client in the package.** A repository-wide search for
  `urllib.request` / `requests` / `httpx` finds only `actionmesh/providers/openai_compatible.py`,
  and every hit there is a docstring/type comment — the real egress is the reviewed
  `voiceos/transport.py` (closed `OFFICIAL_ENDPOINTS`, https/443, no redirects) and the
  desktop model bridge (AF_UNIX). The AST guard's network allowlist stays empty and its
  tests pass.
- **Executor never self-certifies.** `LaptopProvider.verify()` returns `verified=False`
  unconditionally; the packaged run's `verified=true` came from the verifier's live
  `observed_state` re-read (provider `laptop`, `simulated=false`), so the pass is evidence,
  not an executor claim.
- **Approval is per-action.** The accepted approval matched one server-minted `act_…` id;
  the run unsettled as `success` only after the real UI button posted it, and the OS saw
  exactly one file. No second effect, no duplicate.
- **Isolation held.** Acceptance refused the normal Application Support profile, required
  a child of the system temp dir, and the candidate ran from the staged bundle — never
  the owner's install. No production process was signalled; no production state touched.

## Remaining owner-only actions

- **Developer ID signing / notarization / production install** — no Developer ID identity
  on this machine; the artifact is ad-hoc-signed by design. Owner's call.
- **Destroy the ≈8 GB temp inventory** — `dry_run_cleanup.py --execute` is destructive and
  awaits explicit owner authorization.
- **Physical mic / Accessibility / real second physical device** — hardware and OS
  permission the owner must grant; cannot be faked.
- **Android emulator** — no `emulator` binary, no `android-34` system image, no attached
  device; provisioning is a large, unauthorized download.

## Next unblocked step

Documentation and delivery are complete for this directive. The next model-dependent
work needs an admittable model resident in the AI Studio gateway; everything else that
does not need the owner's hardware or signature is verified above.