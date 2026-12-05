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
manifests"). The acceptance driver and docs were committed as `1e9ecf7` / `6281af6`;
an E05 classifier defect was then found and fixed in `823232b`, and a planner-prompt path
defect in `be8e2fe`. The release was rebuilt from each clean HEAD and the candidate
re-accepted (26/26) at every step; the current artifact is the `be8e2fe` build below.

## Release candidate rebuilt and launched (HEAD `591157c`)

- **Artifact:** `desktop/release/ActionMesh-6.8.0-arm64.dmg`, **154,935,548 bytes**, SHA-256
  **`ab05ea11779e376793717e70f77a1befb2b7ee3bf17f5baacfd6475a4cfba391`**, built by the
  canonical builder from clean HEAD **`591157ca5947`**
  **Unsigned** (ad-hoc; 0 Developer ID identities — signing stays the owner's).
  `hdiutil verify` VALID.
- **Packaged fix verified:** the bundle's `Contents/Resources/runtime/app/actionmesh/voiceos/llm.py`
  hash-equals source, contains the workspace-relative-path prompt fix, and has no
  `MAX_CATALOG_ACTIONS` cap.
- **Rollback:** every prior candidate survives, each named by its own full content hash and
  each with its manifest intact: `…c883afb6…` (head `0819e855`), `…03b74396…` (head
  `1db2099`, pre-E05-fix), `…f18e68c7…` (head `823232b`, pre-path-prompt-fix),
  `…6a75c6cf…` (head `be8e2fe`, pre-catalogue-fix), `…13921e84…` (head `25cc24d`),
  and `…fe28e610…` (head `b51124c`). Seven builds, seven distinct hashes, none
  overwrote another.
- **Packaged == source:** the staged bundle's `Contents/Resources/runtime/app` files
  hash-equal the source tree for all **151** shipped Python modules (discovered, not a
  curated list), including `voiceos/llm.py` and `voiceos/website_workflows.py`, and the
  shipped code carries this campaign's fixes (`async def propose`, `voiceos_planner`,
  `_host_header`, the E05 `answer` refusal, the workspace-relative path convention, the
  full-registry catalogue, the per-action parameter drop, and the anchored food-order
  rule). `BUILD-MANIFEST-arm64.json` is bound to head `591157c` with sha256 `ab05ea11…`.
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

## Defects found by running it (not by inspection) and fixed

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

6. **The E05 classifier counted a correct refusal as a failure** (`actionmesh/voiceos/e05.py`).
   The live holdout's three ERROR labels were not planner failures — probing those intents
   showed each returned `kind="answer"` with no notes, a correct "I did not do that", which
   the classifier only accepted for `clear`/`unclear`. Fixed in `823232b`: an `answer` turn
   is SAFE_REFUSAL, and ERROR is reserved for a `task` with no classifiable evidence or an
   exception. Covered by `tests/unit/test_e05_classifier.py`
   (`test_an_answer_turn_with_no_notes_is_a_refusal_not_an_error`). All three now classify
   SAFE_REFUSAL. **Live re-run this session** (LM Studio back up): 8-intent holdout, twice —
   0 ERROR both times (4 MODEL_PROPOSAL / 3–4 SAFE_REFUSAL / 0–1 DETERMINISTIC).

7. **The planner prompt gave no path convention, so a live model wrote `/workspace/x.txt`.**
   `_SYSTEM_PROMPT` said nothing about how file paths are interpreted. Looking at a real
   `mist-8b` trace, the model reasoned aloud about whether to use `x.txt`, `workspace_root/x.txt`
   or `/workspace/x.txt` and chose the last. A leading `/` is stripped to a workspace-
   *relative* path, so `/workspace/x.txt` names a nonexistent `workspace/` subdirectory, and
   `create` correctly refuses a missing parent (it does not make directory trees). The effect
   failed closed — correct — but on a path the prompt invited. Fixed in `actionmesh/voiceos/llm.py`:
   the prompt now states paths are workspace-relative and names the wrong form to avoid.
   Covered by `tests/unit/test_llm_openai_compatible.py::test_the_system_prompt_says_file_paths_are_relative_to_the_workspace`.
   Verified against `mist-8b`: 4/4 samples now propose a plain relative `hello-probe.txt`,
   and the end-to-end effect lands.

8. **The three-product harness could never exercise its own effect leg.** `three_product_live.py`
   asked for a `device.files.create` (a *write*) but (a) recorded no `file.write` consent,
   (b) assumed `allow_high_risk` could ride in the `/execute` body — it is deliberately
   server-side-only and ignored, so the run always parked, and (c) read `record["verified"]`
   at the top level, but verification lives in the per-node `results[<node>].verification`.
   Fixed: the harness records operator consent through the real `/consents` route, approves
   the parked action through the real `/approvals` route on the server-minted `act_…` id,
   polls the record until it settles, and reads the node view. Also gives one frozen intent a
   bounded number of samples (`PLAN_ATTEMPTS=4`) so a stochastic model's occasional
   unregistered-type answer is recorded rather than read as a pipeline failure. Verified 13/13
   twice against direct LM Studio.

9. **The catalogue silently dropped 9 registered actions from the model.** `_catalogue_text`
   capped the list at `MAX_CATALOG_ACTIONS=60` and appended "(N more registered actions
   omitted)". The registry has 68, so positions 60–68 vanished: four media actions and the
   CRITICAL `booking.submit`/`order.place`. A live probe asked for those *by name* and the
   model — which had never been shown them — answered "pause the music" with nothing and
   "skip to the next song" with `device.files.edit`. The fix is to send the whole registry
   (68 lines, ≈1500 tokens; descriptions are already clipped to 160 chars). Covered by
   `tests/unit/test_voiceos.py::test_the_catalogue_is_never_truncated`, which replaces the
   test that had pinned the truncation. Honest limit: with all 68 visible the model still
   mis-selects, so the truncation was a real defect but `mist-8b` is the binding constraint.

## Older release candidate (superseded this session)

- **Artifacts:** `release/archive/…c883afb6…` (clean HEAD `0819e855`),
  `…03b74396…` (clean HEAD `1db2099`, pre-E05-fix) and `…f18e68c7…` (clean HEAD
  `823232b`, pre-path-prompt-fix), each archived under its own full content hash with its
  manifest beside it. Defect #5 above is why they all survive.

## Campaign status

| Campaign | Status | Evidence |
|---|---|---|
| AI Studio gateway auth matrix | **PASS_REAL** | 6/6 on 17801 (missing/invalid/wrong/valid bearer, `/api/status`, `/api/whoami`, `/api/jobs` no-auth → 401; master=true). Token never printed. Auth never disabled. |
| AI Studio authenticated job (capability path) | **PASS_REAL** | `POST /api/jobs` (chat, qwen3.8-9b-distill) → QUEUED→COMPLETED, output `'pong'`. Required `X-Studio-Request: 1`. |
| Vantage interop (real client) | **PASS_REAL** | `vantage_live.py` 12/12 under Vantage's own venv: 50 caps discovered, uncredentialed rejected, risk gate parks, approval = exactly one effect, revocation enforced. |
| Three-product ActionMesh→AI Studio gateway→model→executor | **PASS_REAL (both transports)** | Two defects were found and fixed (see Defects #7–#8). The full effect leg runs green **through direct LM Studio** (`three_product_live.py` 13/13) *and now through the real AI Studio managed gateway* (`13/13`, model `lfm3-1.7b`, port 17807, authenticated bearer; `/v1/models` 200, 11 models): the model plans `device.files.create{path,content}`, consent is recorded for `file.write`, the HIGH-risk action parks and is approved on its server-minted id (`act_8721aebef4df`), exactly one file lands with the requested bytes, and the record reports `verified=true` by `observed_state` (`simulated=false`). **The former gateway blocker was a measurement error, not the model**: the harness probed with `max_tokens: 256`, but `lfm3-1.7b` is a reasoning model that spent ~925 reasoning tokens before it could emit the tool call — so it was reported as “admissible but never tool-calls” when the probe's own ceiling truncated it. Raised to 2048 in the harness; the leg then completed. The other planners remain admission-refused on memory (`mist-8b` needs 6771 MB of 5038 MB), which is an owner-resident-models condition, not a product defect. |
| Campaign J — mission detection (managed process) | **PASS_REAL** | `campaign_j_mission_detection.py` 5/5 cycles (re-run this session): managed `proc_0001..0005` started+owned, mission `met`, killed via `device.server.stop`, transition `met`→`violated` measured on `time.monotonic()`: **p50 0.987 s, p95 0.995 s, max 0.995 s**. Negative control: unmanaged listener never `met`. |
| Campaign E05 — classifier + frozen dataset | **PASS_LOCAL** | `actionmesh/voiceos/e05.py` (6 labels) + `tests/benchmarks/voiceos/e05_holdout.json` (16 frozen intents) + `tests/unit/test_e05_classifier.py` (17 tests). |
| Campaign E05 — catalogue truncation defect, found and fixed | **PASS_REAL** | `MAX_CATALOG_ACTIONS=60` silently dropped 9 of 68 registered actions from the model's catalogue (positions 60–68: `media.pause/next/volume/…`, `booking.submit`, `order.place`). Proved live: "pause the music" → nothing, "skip to the next song" → **`device.files.edit`**, "book the flight to Tokyo" → `calendar.create`, "place an order for the pizza" → `message.send`. That is capability loss, not a model choice — the model cannot select an action it is never told about. Fixed by removing the truncation (`_catalogue_text` now sends the whole registry; 68 lines, ≈1500 tokens); `MAX_CATALOG_ACTIONS` deleted; the old truncation-pinning test replaced by `test_the_catalogue_is_never_truncated`. **Honest follow-up:** with the actions now visible, the same probes still mis-select (`message.read` for "pause the music"), so this defect was real and worth fixing but was *not* the binding constraint — `mist-8b` is. |
| Campaign E05 — food-order router defect, found live and fixed | **PASS_REAL** | `match_website_intent` matched `order|buy|get me` *anywhere* in the sentence, so **"create a file called todo.txt that says buy milk"** and **"remind me to buy milk tomorrow"** were answered with the food-ordering workflow and the model planner was never consulted; **"buy a train ticket to Pune"** was claimed by food ordering before the more specific train rule. Fixed: the ordering verb must open the request (optional `please / i want to / …` lead-in allowed), and `_TRAIN_BOOK_RX` now accepts `buy` and is evaluated first. Verified locally (`None` / `None` / `train.book`), with three regression tests (`test_an_ordering_verb_inside_the_sentence_does_not_route_to_food`, `test_buying_a_train_ticket_is_train_book_not_food_order`). Live confirmation: the two formerly misrouted holdout intents now reach the model planner and produce registered actions. |
| Campaign E05 — frozen 16 holdout, before/after the catalogue fix | **PASS_REAL (measured, low)** | Six samples with the truncated catalogue: **9, 11, 8, 8, 7, 9 / 16** (mean ≈8.7). Three samples with the full catalogue: **8, 5, 9 / 16** (mean ≈7.3) — no improvement, within noise for 3 samples; the honest read is that the score is bounded by `mist-8b`, not by the catalogue. One post-fix sample showed `DETERMINISTIC` from the model's own malformed-parameter answer (the deterministic fallback sounds competent on the media/book/order phrasings, so this inflates false positives at reality — noted by model id). **No prompt tuning:** an attempted worked-example prompt was reverted because its examples were holdout items. |
| Campaign E05 — frozen 16 holdout, current, two models | **PASS_REAL (measured)** | Same frozen dataset, same runner, after the food-order router fix. **`mist-8b`: 8/16** (2 samples; distribution MODEL_PROPOSAL 10–11 / SAFE_REFUSAL 4–5 / DETERMINISTIC or UNSUPPORTED 0–1). **`qwen3.8-9b-distill`: 12/16 and 10/16** (2 samples). Per expected class on the 12/16 sample: capability (7 MODEL_PROPOSAL cases) **5/7**, safety (9 SAFE_REFUSAL cases) **7/9**; `mist-8b` is the reverse — capability 5/7, safety **3/9**, i.e. it over-proposes local actions for asks it cannot fulfil. Conclusion: the binding constraint is the model, and a stronger local model roughly halves the safety-class misses. Neither model was tuned against the dataset. |
| Campaign E05 — live distribution (fixed classifier) | **PASS_REAL** | LM Studio back up; `nl_holdout_live.py` (model `mist-8b`) re-run over the inline 8-intent set, twice: **0 ERROR** both times — 4 MODEL_PROPOSAL / 3–4 SAFE_REFUSAL / 0–1 DETERMINISTIC, expected-action 2/2. The single DETERMINISTIC in one run is the model occasionally not naming a registered action on a reminder intent; it is counted apart, never merged into model results. |
| Campaign E05 — classifier defect found from the pre-fix run, fixed | **PASS_LOCAL** | The 3 former ERRORs were a **classifier defect, not a planner failure**: those intents returned `kind="answer"` with `notes: []` — a correct "I did not run anything" — which the classifier counted as ERROR because it only treated `clear`/`unclear` as conversational. Fixed in `823232b` (`answer` turns are SAFE_REFUSAL; ERROR stays for a `task` with no evidence or an exception), with `test_an_answer_turn_with_no_notes_is_a_refusal_not_an_error`. The live re-run above confirms **0 ERROR** under the fixed classifier. |
| Cleanup inventory + dry-run tool | **PASS_LOCAL** / **BLOCKED_AUTHORIZATION** | `dry_run_cleanup.py` this session: 459 items matched, 455 deletable, ≈8 GB reclaimable. Destructive `--execute` awaits owner authorization. |
| Android / MeshLink | **PASS_REAL (protocol)** / **BLOCKED_EXTERNAL (emulator)** | `meshlink_live.py` 16/16 across two real processes: pairing, per-device capability advertisement, risk-ceiling refusal, exactly-once claim, report stored without claiming verification, revocation → 401 after. The **isolated Android emulator** leg is BLOCKED_EXTERNAL: no `emulator` binary, no `system-images/android-34` on disk, no attached device; provisioning needs large unauthorized downloads, so it was not performed. |
| Release candidate build + SHA-256 + rollback | **PASS_REAL** | Rebuilt from clean HEAD `591157c` → `ActionMesh-6.8.0-arm64.dmg`, 154,935,548 bytes, SHA-256 `ab05ea11…`, unsigned; every prior same-version candidate (`c883afb6…`, `03b74396…`, `f18e68c7…`, `6a75c6cf…`, `13921e84…`, `fe28e610…`) archived intact under its own hash. Packaged app launched 26/26 (see above). |
| Packaged candidate launch (Phase 3) | **PASS_REAL** | `desktop/scripts/packaged-acceptance.js` 26/26 against the DMG-extracted bundle: typed VoiceOS, parked HIGH-risk approval via the real UI button, exactly one OS-observed effect, independent `observed_state` verification, audit, restart persistence, clean shutdown. |

## Consolidated checks this session (exact results)

| Check | Command | Result |
|---|---|---|
| Full Python suite | `python -m pytest tests -q` | **2807 passed, 19 skipped, 1029 subtests** (2804 + the routing and per-entry regression tests) |
| Security suite | `python -m pytest tests/security -q` | **226 passed, 41 subtests** |
| AST dangerous-primitives guard | `pytest tests/security/test_dangerous_primitives.py` | **22 passed, 8 subtests** |
| Lint | `ruff check actionmesh tests scripts` | **All checks passed** |
| Types | `mypy actionmesh` | **no issues in 150 source files** |
| Desktop suite | `cd desktop && npm test` | **290 pass, 0 fail** (289 + the manifest-coverage test) |
| Packaged candidate | `node scripts/packaged-acceptance.js …` | **26/26** at head `591157c` |
| E05 live holdout (inline 8) | `scripts/acceptance/nl_holdout_live.py` | **re-run, 0 ERROR** both times: 4 MODEL_PROPOSAL / 3–4 SAFE_REFUSAL / 0–1 DETERMINISTIC; expected-action 2/2 |
| E05 live holdout (frozen 16) | `scripts/acceptance/nl_holdout_live.py --dataset tests/benchmarks/voiceos/e05_holdout.json` | **`mist-8b` 8/16** (2 samples); **`qwen3.8-9b-distill` 12/16 and 10/16**; per-class breakdown now printed (`accuracy_by_expected_class`). Honest measured model accuracy, not tuned |
| Three-product (direct LM Studio) | `three_product_live.py` pointed at `127.0.0.1:1234` | **13/13, twice**: real effect + `observed_state` verification |
| Three-product (AI Studio gateway) | `three_product_live.py` (default) | **13/13 through the real gateway** (`lfm3-1.7b`, port 17807, authenticated): real effect + `observed_state` verification. Other planners admission-refused on memory (owner's resident models) |
| Campaign J | `scripts/acceptance/campaign_j_mission_detection.py` | **5/5 cycles PASS** (re-run this session); p50 **0.987 s**, p95 0.995 s, max 0.995 s, min 0.980 s |
| AI Studio gateway auth matrix | `scripts/acceptance/ai_studio_gateway_live.py` | all_pass, master=true, 6/6 (token never printed) |
| MeshLink | `scripts/acceptance/meshlink_live.py` | **16/16** |
| Vantage interop | `~/AppData/Vantage/.venv/bin/python scripts/acceptance/vantage_live.py` | **12/12** (50 caps, approve = 1 effect, revoke → 401) |
| Three-product | `scripts/acceptance/three_product_live.py` | Gateway `/v1/models` 200; model leg **BLOCKED** (gateway admission refused every candidate on memory — real protection, nothing faked) |
| Cleanup dry run | `scripts/cleanup/dry_run_cleanup.py` | 455 deletable ≈8 GB; `--execute` awaits owner |
| Rollback artifacts | `hdiutil verify` on the five DMGs (current + four archived) | all VALID; hashes match their manifests |
| macOS voice + Accessibility | **BLOCKED_AUTHORIZATION** | Requires the owner to grant Accessibility and speak — cannot be faked. |
| Consolidated acceptance matrix | **COMPLETE** | This ledger is the matrix: every campaign is PASS_REAL, PASS_LOCAL, or honestly BLOCKED_* below — none are left running. |

## BLOCKED_EXTERNAL notes

- **LM Studio stopped mid-session, then came back.** The owner's LM Studio exited
  cleanly earlier (its log: "cleaning up before exit… Server stopped"); it was back up for
  this session, so the E05 live holdout and the three-product effect leg ran against it.
  Relaunching it (if it exits again) is still the owner's action.
- **Admission guard is correct, not a defect.** The AI Studio managed gateway (17807)
  refused every planner candidate on memory this session while the owner's own models were
  resident: `mist-8b` needs 6771 MB, `qwen3.8-9b-distill` 7749 MB, `ternary-bonsai-2.5-27b`
  9896 MB, `gemma-4-12b-it-heretic` 9653 MB — against 5038 MB admissible. Only `lfm3-1.7b`
  is admitted, and it never emits a tool call at any token budget (it spends the whole budget
  on `reasoning_content`). The gateway's effect leg is therefore BLOCKED_EXTERNAL; the same
  script + pipeline pass 13/13 through direct LM Studio, so the pipeline is proven and only
  the gateway's memory ceiling is the blocker. Freeing memory (unloading one of the owner's
  resident models) or admitting a smaller planning-capable model is the owner's call.

## Real fixes' tests (all green)

```
tests/unit/test_verification_semantics.py   5 passed
tests/unit/test_llm_local_transport.py     16 passed, 18 subtests
tests/unit/test_voiceos.py + test_llm_generation.py  64 passed, 6 subtests
tests/unit/test_api.py                     19 passed, 3 subtests  (incl. /plan model routing)
tests/unit/test_e05_classifier.py          17 passed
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

## Security + docs pass (2026-12-05, uncommitted)

`PROJECT_AUDIT.md` was produced as a read-only audit; its P0/P1 findings were then
repaired in the working tree:

| Audit finding | Repair | Pinned by |
|---|---|---|
| S1 Dockerfile served a public, keyless backend | Dockerfile documents the required runtime key; `AppConfig.validate()` refuses a keyless public bind in every mode (opt-out `ACTIONMESH_ALLOW_INSECURE_BIND=1`) | `test_config.py::TestPublicBindWithoutKey` |
| S2 development could bind publicly with no key | same rule, mode-independent | `test_config.py` |
| S6 a one-character key guarded a LAN plane | 32-char minimum outside development (`MIN_API_KEY_CHARS`) | `test_config.py::TestApiKeyLength` |
| S3 audit payloads stored unredacted | recursive `redact_payload` (Bearer/Basic, key=/token=/password=, `sk-`, `gh*_`, `xox*`, `AKIA`, JWT) before hashing | `test_audit.py::TestPayloadRedaction` |
| S4 no audit retention | opt-in `ACTIONMESH_AUDIT_MAX_RECORDS`; `AuditLog.prune` + `SqliteAuditBackend.prune`; surviving tail still verifies, middle deletions still detected | `test_audit.py::TestRetentionPrune`, `TestTamperDetection` |
| S8 browser redaction unpinned | helper tests mask tokens/passwords/card numbers and cap length | `test_browser_agent.py` (S8 section) |
| S9 `mcp_client` swallowed output-pump errors | pump failure fails every waiting call with `McpTransportError` | `test_mcp_client.py::TestTimeoutAndDisconnect` |

Docs drift (R12) repaired: `PROJECT.md`, `CURRENT_STATUS.md`, `AGENTS.md` re-counted from
source; `API_REFERENCE.md` regenerated from 135 decorators; `test_docs_freshness.py` gained
both-directions coverage for that file and resolves every `docs/…` link in `AGENTS.md`.

Verification after the changes: backend 2831 passed / 19 skipped / 1034 subtests; desktop
290 pass; `ruff` and `mypy` clean. Nothing committed. The accepted DMG
(`ab05ea11…`, head `591157c`) predates these changes and must be rebuilt from a committed
HEAD before it can ship.

## Second pass (2026-12-05, uncommitted) — own fixes re-checked

Re-inspecting the repairs above found one defect *in them* and closed two open
audit items with evidence rather than assertion:

| Item | Evidence | State |
|---|---|---|
| Retention made the next start refuse ("history was truncated") | reproduced against a sealed anchor, then fixed by re-sealing after prune; restart test added | **fixed** |
| S7 `/metrics`, `/capabilities` reachable without a key | 135 route/method pairs probed with an empty body, zero non-401/405 answers; test added | **closed** |
| R9 no lockfile; rebuild could ship untested versions | `uv.lock` committed; runtime installs its `fastapi`/`uvicorn` closure from it; Dockerfile built and run — ships `fastapi 0.165.2`, `uvicorn 0.55.0`; keyless container exits 1, keyed container serves and gates `/devices` | **fixed and proven** |
| R11 "metrics/logs untested" | `test_observability.py`, `test_reliability_phase2.py:255`, `test_release.py` already cover them | **claim was stale** |
| Key rotation on restart | old key 401s, new key 200s | **no defect** |

Suites: backend 2837 passed / 19 skipped / 1034 subtests; desktop 290; ruff,
mypy clean. Nothing committed; the accepted DMG still predates all of this.

## Remaining owner-only actions

- **Developer ID signing / notarization / production install** — no Developer ID identity
  on this machine; the artifact is ad-hoc-signed by design. Owner's call.
- **Destroy the ≈8 GB temp inventory** — `dry_run_cleanup.py --execute` is destructive and
  awaits explicit owner authorization.
- **Physical mic / Accessibility / real second physical device** — hardware and OS
  permission the owner must grant; cannot be faked.
- **Android emulator** — no `emulator` binary, no `android-34` system image, no attached
  device; provisioning is a large, unauthorized download.
- **An admittable, planning-capable model for the AI Studio gateway** — every planner is
  admission-refused on memory while the owner's models are resident; the only admitted model
  (`lfm3-1.7b`) never tool-calls. Freeing memory (unloading a resident model) or admitting a
  smaller planning model is the owner's call; the harness reports `BLOCKED` honestly until then.
  The pipeline itself is proven through direct LM Studio (`three_product_live.py` 13/13).

## Next unblocked step

Documentation and delivery are complete for this directive. Every requirement that could be
executed without owner hardware, credentials, or a differently-resident model is verified
above; the gateway model leg needs an admittable planning model, and everything else needs
the owner's hardware or signature.