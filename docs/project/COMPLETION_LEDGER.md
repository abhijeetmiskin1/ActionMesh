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

Baseline: HEAD `67025c9` ("Add final truthful acceptance matrix"). The only commit
below is historical; work in this ledger is uncommitted until the owner asks to commit.

## Defects found by running it (not by inspection) and fixed this session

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

## Release candidate built this session

- **Artifact:** `desktop/release/ActionMesh-6.8.0-arm64.dmg`, SHA-256 `c883afb6…`,
  built from clean HEAD `0819e855`, tree clean. **Unsigned** (0 Developer ID identities —
  ad-hoc signature; signing stays the owner's).
- **Verified packaged == source:** the DMG's `ActionMesh.app` contains the committed code
  (`async def propose`, `voiceos_planner`, `_host_header` present), and
  `BUILD-MANIFEST-arm64.json` (head `0819e855`, DMG hash `c883afb6…`) matches the artifact
  on disk; `bundled_files` hashes equal `files` hashes.
- **Rollback:** a prior same-version candidate is archived under
  `release/archive/ActionMesh-6.8.0-<full-sha256>.dmg` (full hash keyed, so builds never
  collide). The earlier `c381348` artifact (`c6a1213…`) was lost when electron-builder
  overwrote the same-version path on the first rebuild — the defect this fix closes. A
  future rollback is "install a DMG from `release/archive/`".

## Campaign status

| Campaign | Status | Evidence |
|---|---|---|
| AI Studio gateway auth matrix | **PASS_REAL** | 6/6 on 17801 (missing/invalid/wrong/valid bearer, `/api/status`, `/api/whoami`, `/api/jobs` no-auth → 401; master=true). Token never printed. Auth never disabled. |
| AI Studio authenticated job (capability path) | **PASS_REAL** | `POST /api/jobs` (chat, qwen3.8-9b-distill) → QUEUED→COMPLETED, output `'pong'`. Required `X-Studio-Request: 1`. |
| Vantage interop (real client) | **PASS_REAL** | `vantage_live.py` 12/12 under Vantage's own venv: 50 caps discovered, uncredentialed rejected, risk gate parks, approval = exactly one effect, revocation enforced. |
| Three-product ActionMesh→AI Studio gateway→model→executor | **PASS_REAL (through the model)** | After the `Host` fix: planner reached the model and proposed `device.files.create{path,content}` via `planned by openai_compatible`. The full file-effect + verification legs still need a model that plans *and* an admittable model resident — see BLOCKED_EXTERNAL below. |
| Campaign J — mission detection (managed process) | **PASS_REAL** | `campaign_j_mission_detection.py` 5/5 cycles: managed `proc_0001..0005` started+owned, mission `met`, killed via `device.server.stop`, transition `met`→`violated` measured on `time.monotonic()`: **p50 0.976 s, p95 1.092 s, max 1.092 s**. Negative control: unmanaged listener never `met`. |
| Campaign E05 — classifier + frozen dataset | **PASS_LOCAL** | `actionmesh/voiceos/e05.py` (6 labels) + `tests/benchmarks/voiceos/e05_holdout.json` (16 frozen intents) + `tests/unit/test_e05_classifier.py` (16 tests). |
| Campaign E05 — live distribution | **BLOCKED_EXTERNAL** | LM Studio (127.0.0.1:1234) is stopped (owner closed it; clean "Server stopped" log at 23:12:59). `nl_holdout_live.py` skips cleanly. Not our defect; re-run when the model server is up. |
| Cleanup inventory + dry-run tool | **PASS_LOCAL** / **BLOCKED_AUTHORIZATION** | Tool + `CLEANUP_INVENTORY.md` done; dry run reports 447 deletable, ≈8 GB. Destructive `--execute` awaits owner authorization. |
| Android / MeshLink | **PASS_REAL (protocol)** / **BLOCKED_EXTERNAL (emulator)** | `meshlink_live.py` 16/16 across two real processes: pairing, per-device capability advertisement, risk-ceiling refusal, exactly-once claim, report stored without claiming verification, revocation → 401 after. The **isolated Android emulator** leg is BLOCKED_EXTERNAL: no `emulator` binary, no `system-images/android-34` on disk, no attached device; provisioning needs large unauthorized downloads, so it was not performed. |
| Release candidate build + SHA-256 + rollback | **READY / BLOCKED_AUTHORIZATION (commit)** | All prerequisites verified: local Electron dist resolves, `electron-builder` 26.18.0 present, desktop suite 156/156 green (incl. the release build guard `build_release.test.js`). The canonical builder refuses a dirty tree and binds the artifact to a commit — so building now requires committing this session's 7 modified + 10 new files. Committing is the owner's explicit decision; the build then runs `node scripts/release/build_release.js`, which writes a source-bound manifest (commit+tree+sbom+SHA-256) and verifies packaged == source. **Not built this session by design.** |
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

## Next unblocked step

Release-candidate build (does not need a model), then the consolidated acceptance
matrix. Re-run the model-dependent campaigns when LM Studio is back up.