# Release record — ActionMesh 6.8.0 (r15)

*Produced 2026-12-06 from committed HEAD. Light/dark desktop shell, bundled Python backend, ad-hoc signature (unsigned by design — Developer ID is owner-only).*

> **Current candidate (supersedes the artifact table below).** Built from committed HEAD `4677006`
> after the Keychain launch/shutdown repair: `desktop/release/actionmesh-v6-8-r15/ActionMesh-6.8.0-arm64.dmg`,
> SHA-256 `8d6222972f6b019dbff993f7d2b3be26c6db724ae58cc5167c0e8f49c944488b`, 169,214,151 bytes,
> packaged acceptance **26/26**. The table below records the earlier accepted build at the canonical
> path `desktop/release/ActionMesh-6.8.0-arm64.dmg`, which remains the rollback and is unchanged.

## Artifact

| Field | Value |
|---|---|
| DMG | `desktop/release/ActionMesh-6.8.0-arm64.dmg` |
| SHA-256 | `8e3c3444eb8725a276e3016271153cc55a2765728f4052c1b75a46dd42d6b4d9` |
| Bytes | 169,208,728 |
| Source revision | `21236066505dd1c47628640360cc9be54e5f1a52` |
| Source fingerprint | `474052bbf6197f91bdbbbd52cf585a5a…` |
| Immutable manifest | `desktop/release/ActionMesh-6.8.0-8e3c3444eb87….manifest.json` |
| Build manifest | `desktop/release/BUILD-MANIFEST-arm64.json` (162 files hashed) |
| Bundle id | `com.actionmesh.voiceos` |
| Signature | ad-hoc, `codesign --verify --deep --strict` passes |
| Rollback | `desktop/release/archive/ActionMesh-6.8.0-ab05ea11…-rollback.dmg`, SHA-256 `c7fbe65946c8856196b988e1c7c20c10eae13fecebbf599297b1e7ce3b71bfc1` |

The rollback image is the preserved **r12 bundle source**, re-signed and re-containerized; it is
not byte-identical to the original `ab05ea11` DMG (that DMG was replaced at the canonical path
before it was archived — a process defect recorded here rather than hidden). Its app source is
the accepted r12 build.

## Runtime

Bundled Python 3.12.16 (python-build-standalone), installed from `uv.lock`:

`annotated-doc 0.0.7`, `annotated-types 0.8.0`, `anyio 4.16.0`, `click 8.5.1`, `fastapi 0.165.2`,
`h11 0.16.0`, `idna 3.21`, `opentelemetry-api 1.46.1`, `pydantic 2.14.4`, `pydantic-core 2.50.5`,
`starlette 1.10.0`, `typing-extensions 4.16.0`, `typing-inspection 0.4.5`, `uvicorn 0.55.0`

Verified inside the packaged app, not only the lock.

## Acceptance (packaged, mounted DMG, isolated profile)

`node scripts/packaged-acceptance.js` — **26/26 PASS**, exit 0. Highlights:

- launched from the mounted bundle; backend via bundled Python; renderer exposes only its bridge
- typed VoiceOS turn proposed and ran nothing (`executions 0 -> 0`)
- HIGH-risk file creation parked; the real Approvals UI approved the server-minted action id;
  exactly one OS-observed file with the requested content, no duplicate
- execution record reports independent confirmation (`observed_state`, `verified=true`)
- audit chain verified (17 records); execution and chain survived a backend restart
- shutdown left no orphaned backend, no listener on the debug port, port released

## Consolidated suites at this HEAD

- backend **2837 passed** / 19 skipped / 1034 subtests
- security **226 passed**
- desktop **293 passed** (290 at first acceptance + 3 DMG-gate tests)
- `ruff` clean; `mypy` clean (150 files)
- Docker image built from the lock and exercised: keyless exits 1 with the config error;
  keyed serves `/health` 200 and `/ready` 401 unkeyed / 200 keyed on the container's own port
  8080; installed versions read back as fastapi 0.165.2, uvicorn 0.55.0, pydantic 2.14.4,
  starlette 1.10.0
- runtime closure reproduced from the committed lock: 14 pins
  (`scripts/bundle_runtime.locked_runtime_requirements()`)

## Defects found and repaired during this closure

1. **Stale runtime reuse** — the bundler installed only when packages were absent, so an old venv
   shipped fastapi 0.162.2 into a manifest that claimed 0.165.2. Now compares the whole locked
   closure and fails the build if anything did not land.
2. **Closure verification** — the post-install check compared 14 packages against a four-attribute
   probe and PEP-503 names differ (`pydantic_core`). Now reads `importlib.metadata` and normalizes.
3. **Invalid DMG signature** — electron-builder's DMG copy lost `_CodeSignature/CodeResources`.
   The shippable image is now produced by `desktop/scripts/package_dmg.js`, which stages the
   strict-verified `.app`, re-signs it from its real tree, and re-verifies the mounted result;
   the r15 builder calls it and records the image hash in `DMG-MANIFEST-arm64.json`.
4. **Acceptance identity** — the harness requires `com.actionmesh.voiceos`; the r14 bundle used a
   suffix. r15 carries the production identity.
5. **Runtime version probe (post-acceptance hardening)** — `_installed_versions()` keyed names by
   `lower()` while the expected pins were PEP-503 normalized, so `pydantic_core` and
   `typing_extensions` could never match `pydantic-core`/`typing-extensions`; repeated here
   against the bundled interpreter (it reports the underscore names) and fixed with `_normalize()`
   applied on both sides. The closure parser also now refuses a duplicate package name carrying a
   different version instead of silently keeping the last. Regression tests:
   `tests/unit/test_release.py::TestRuntimeDependenciesAreLocked`.

## Post-acceptance rebuild (candidate produced by the repaired build path)

After defects 3 and 5 were repaired, the candidate was rebuilt from committed HEAD through
`desktop/scripts/build_acceptance_v68r15.js`, which now also writes the DMG:

| Field | Value |
|---|---|
| Image | `desktop/release/actionmesh-v6-8-r15/ActionMesh-6.8.0-arm64.dmg` |
| SHA-256 | `dec2f4ea33893bf645fb97a771780adaa7f6b02f78743b718750cd158dc7668e` |
| Bytes | 169,209,124 |
| Build manifest | `desktop/release/actionmesh-v6-8-r15/BUILD-MANIFEST-arm64.json` (162 files) |
| Image manifest | `desktop/release/actionmesh-v6-8-r15/DMG-MANIFEST-arm64.json` |
| Mounted app | `codesign --verify --deep --strict` **passes** (the r14 failure did not recur) |
| Runtime | exactly the 14 locked pins (verified in the staged interpreter) |

The previously accepted image at the canonical path is untouched and remains the rollback for
this rebuild. The `release/actionmesh-v6-8-r15-beta` copy of the earlier output was kept aside, not
deleted.

### Keychain launch blocker — root cause found and repaired

The rebuilt image launched but stalled before `/ready`, and after SIGTERM it ran its whole cleanup
(`app.exit(0)`, `process.exit(0)`) and still never terminated. Both symptoms were one cause, found
by control experiment and a process sample:

- The shell touched the macOS Keychain synchronously during boot. `safeStorage.isEncryptionAvailable()`
  is a blocking `SecItemCopyMatching`; `SettingsStore.load()` also called `decryptString` in the
  constructor. On a security session with an unanswered authorization prompt, both wait indefinitely,
  so no runtime identity was published and the shell froze.
- The same prompt parks a Security framework worker thread. Chromium's teardown **joins its worker
  threads**, so cooperative exits return while the process stays alive. This is why the fix has to
  avoid the Keychain on the launch path *and* bound shutdown.

Evidence: a process sample showed one thread parked in `SecItemCopyMatching_osx` while the main
thread idled in `ElectronMain`/`mach_msg_msg2_trap`. In a control run with the Keychain calls removed,
the identical instrumented app exited **1 s** after SIGTERM; with them it hung until SIGKILL. Three diagnostic copies with Keychain calls were still alive on this
machine hours later as direct evidence; they were stopped with SIGKILL (their evidence directories
are kept).

Repair (`4677006`):

- `settings.encryptionAvailable()` is cache-only and fails closed; one async warm-up answers it.
  Secrets typed before the answer stay in memory and are committed (or refused) when it settles —
  never written in the clear. `loadSecrets()` is opt-out (`decryptSecrets: false`) so the isolated
  acceptance profile makes no Keychain call at all.
- `provider_bridge` awaits that one-time read before resolving a lane that has a stored key, so a
  configured provider is never reported broken while decryption is settling.
- `main.js` `before-quit` bounds cleanup and, if cooperative exits return with a thread still joined,
  self-SIGKILLs after 10 s. Nothing is left to flush: the audit lives in the backend's own process,
  which is stopped first.

The acceptance profile no longer depends on a macOS authorization owner action. Ordinary launches
still ask for Keychain access when they need it, and are bounded if the prompt is never answered.

### Final rebuilt image (this section supersedes the one above)

Rebuilt from committed HEAD `4677006` through the canonical builder after the repair:

| Field | Value |
|---|---|
| Image | `desktop/release/actionmesh-v6-8-r15/ActionMesh-6.8.0-arm64.dmg` |
| SHA-256 | `8d6222972f6b019dbff993f7d2b3be26c6db724ae58cc5167c0e8f49c944488b` |
| Bytes | 169,214,151 |
| Source revision (in manifest) | `4677006e2c76a7c0168c98ec20bdb86efde0dc6d` |
| Build manifest | `desktop/release/actionmesh-v6-8-r15/BUILD-MANIFEST-arm64.json` |
| Image manifest | `desktop/release/actionmesh-v6-8-r15/DMG-MANIFEST-arm64.json` |
| Mounted app | `codesign --verify --deep --strict` **passes** |
| Runtime | exactly the 14 locked pins (verified in the staged interpreter) |

**Packaged acceptance: 26/26 against the mounted DMG with a fresh isolated profile**, including
the typed VoiceOS turn proposing without running, the HIGH-risk creation parking for approval,
one OS-observed effect, `observed_state` verification, a green 17-record audit chain, survival
across a backend restart, and all three shutdown checks (owned backend exited with the app, debug
port clear, backend port released).

Prior candidate outputs are preserved under timestamped `release/actionmesh-v6-8-r15.*` names; the
previously accepted canonical image is untouched and remains the rollback for this rebuild.

Additional hardening in this pass, independent of the launch blocker:

- `desktop/scripts/package_dmg.js` + `scripts/package_dmg.test.js` (3 tests) — the image gate.
- `desktop/scripts/build_acceptance_v68r15.js` — packages its own DMG, preserves a prior image
  under a timestamped name instead of overwriting or aborting.
- Hand review of `binds_publicly`, audit `verify`/`prune`/`seal`, and the backend claim protocol
  found no defect: link/seq/content checks are per-record; a deleted middle record fails the
  strict contiguity check; stale claims recover via an `EPERM`-aware liveness test and `wx`
  claim creation.

## Owner-only actions (unchanged)

Developer ID signing and notarization; physical microphone and Accessibility grants; a real
second Android device; the destructive ≈8 GB temp cleanup.
