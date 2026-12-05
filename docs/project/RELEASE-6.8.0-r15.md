# Release record — ActionMesh 6.8.0 (r15)

*Produced 2026-12-06 from committed HEAD. Light/dark desktop shell, bundled Python backend, ad-hoc signature (unsigned by design — Developer ID is owner-only).*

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
- desktop **290 passed**
- `ruff` clean; `mypy` clean (150 files)
- Docker image built from the lock and exercised: keyless exits 1 with the config error;
  keyed serves `/health` 200, `/devices` 401 without the key and 200 with it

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

## Owner-only actions (unchanged)

Developer ID signing and notarization; physical microphone and Accessibility grants; a real
second Android device; the destructive ≈8 GB temp cleanup.
