# Owner acceptance package — ActionMesh V7.4

This is the one consolidated list of work that needs **you** (authorization, hardware,
or external applications). Everything internally executable is done and verified; each
item below says what is already proven, what only you can do, how to do it safely, and
whether it blocks standalone or universal release.

Run every acceptance in an isolated, disposable profile — never the production install.
The standard isolated launch is:

```bash
cd desktop && ./node_modules/.bin/electron . --actionmesh-profile /tmp/am-accept-$(date +%s)
```

## Where the product stands (internal, verified)

| | |
|---|---|
| Source | `main`, frozen release commit recorded in `docs/project/release/ActionMesh-6.8.0-arm64.manifest.json` |
| Backend tests | 2755 passed, 19 skipped, 0 failed (+1029 subtests) |
| Desktop tests | 267/267 |
| Static analysis | ruff + mypy clean (148 files) |
| Artifact | `desktop/release/ActionMesh-6.8.0-arm64.dmg` — 155,535,166 bytes, sha256 `ea8e9ecd…6c6fbb`, packaged from `5bcfc38`; source-bound, DMG-contents verified; `hdiutil verify` VALID (built by `desktop/scripts/release/build_release.js`) |
| Signing | **unsigned / ad-hoc** — no Developer ID on this machine |

Gates G01–G21 carry live/integration evidence; see `docs/V7_COMPLETION.md`. The items
below are what that file marks `BLOCKED_EXTERNAL`, plus the packaged-launch step you
declined under DMG-only authorization.

---

## OA-01 — Packaged runtime acceptance  · blocks: packaged release (NOT standalone)

**Already verified (static):** the DMG's bundled `runtime/app/actionmesh` is byte-identical
to source (guard: `verifyPackage`); the bundled CPython imports `actionmesh 0.2.0` from
inside the bundle; arm64; manifest + full SHA-256; no real secrets.

**Not verified:** the packaged app actually launching and running a mission end to end.
That needs authorization to launch an isolated packaged candidate — I must not launch it
under DMG-only authorization.

**What you do:** authorize an isolated install/launch (never the production app), then run:
1. Mount the DMG, copy `ActionMesh.app` to a temp dir, launch with a fresh
   `--actionmesh-profile /tmp/am-pkg-<n>`.
2. Confirm the backend it starts is the bundled one (Settings → Backend shows the bundled
   runtime; no second/stale backend).
3. Create a `keep_service_healthy` mission against a disposable local service, approve one
   repair, confirm the service recovers and the verdict is `met`, restart, confirm the
   mission + receipt persist, then quit cleanly.

**Touches:** one temp profile dir + one disposable service. **Isolation:** nothing writes to
your real profile or DB. **Success evidence:** mission `met`, a receipt, clean shutdown, no
duplicate backend. **Cleanup:** delete the temp dir and the copied `.app`.

**Impact:** blocks a *packaged release* claim. Does NOT block the standalone source
candidate, which is fully verified.

---

## OA-02 — Physical VoiceOS  · blocks: physical voice claim (NOT standalone)

**Already verified:** the voice *turn* behind the browser speech front end — objective
understood, answered in a sentence, never run without a separate press, session created and
advanced, cancel handled (`voiceos_live.py`).

**Not verified:** real microphone capture and human audibility. That needs an actual mic and
OS microphone permission.

**What you do:** grant microphone permission to the dev app, then in Voice Commands speak a
request ("read the file note.txt"), confirm it transcribes, proposes, needs a press, runs
with approval, and the answer is spoken and audible; interrupt mid-speech.

**Touches:** microphone; no files. **Success evidence:** correct transcript, correct action,
audible reply.

---

## OA-03 — Physical MeshLink  · blocks: physical multi-device (NOT standalone)

**Already verified (software):** two real processes over the network protocol — pairing,
credential, risk-ceiling refusal, grant-denied, exactly-once claim, attribution,
revocation→401 (`meshlink_live.py` 16/16).

**Not verified:** a real second device (the Android companion).

**What you do:** install the companion on a second device on the same network, pair it, run a
scoped read on it, confirm target-side observation, disconnect/reconnect, revoke, and confirm
a replayed request is refused.

**Touches:** the second device only. **Success evidence:** the device's own observation of the
action and a refused replay.

---

## OA-04 — macOS Accessibility paths  · blocks: accessibility-assisted UI paths only

**Already verified:** keyboard focus, aria labels, focus-visible ring, dark/light theme
(renderer tests).

**Not verified:** anything that reads the OS accessibility tree — 3 tests skip with "no
accessibility tree on this machine."

**What you do:** grant Accessibility to the dev app in System Settings → Privacy. Then run
`python -m pytest tests/unit/test_agent_provider.py -q` and confirm the 3 skipped tests now
pass. No app behavior changes; it only un-skips the tests.

**Impact:** affects only OS-accessibility-driven capabilities; core flows are unaffected.

---

## OA-05 — Real Vantage  · blocks: live Vantage integration (NOT standalone)

**Already verified:** ActionMesh's side of the versioned `/bridge/v1` contract — 14/14
(contract negotiation, propose→execute→evidence, revoked 401, off-loopback https-only 403,
foreign-actor 404, unknown version 409).

**Not verified:** a run against the actual Vantage application (separate repo, not authorized
here).

**What you do:** point an authorized Vantage dev instance at
`http://127.0.0.1:<port>/bridge/v1`, negotiate the contract, submit an objective, approve, and
confirm the receipt comes back. The procedure is in `docs/project/DEMONSTRATIONS.md` Demo F.

**Impact:** blocks a *live Vantage* claim; ActionMesh's bridge is proven independently.

---

## OA-06 — Real AI Studio  · blocks: AI-Studio-specific integration (NOT standalone)

**Already verified:** production local inference through the real transport (real `mist-8b`,
structured output, no credential leak — `ai_local_transport_live.py` 14/14), with a separate
local-vs-remote trust model.

**Not verified:** AI Studio specifically (not present on this machine). The supported path is
the generic OpenAI-compatible provider — AI Studio is reached through that, not a bespoke
contract, until its interface is documented.

**What you do:** run AI Studio, point
`ACTIONMESH_VOICEOS_OPENAI_COMPATIBLE_BASE_URL` at its compatible endpoint, and run a mission
through it. **Impact:** G22 only; standalone inference already works via any compatible server.

---

## OA-07 — Signing and distribution  · blocks: public distribution (NOT standalone)

**Current state:** the DMG is **unsigned (ad-hoc)**. `codesign -dv` reports no Developer ID
authority; not notarized. This is stated in the manifest, not hidden.

**What you need for public distribution:** an Apple Developer ID Application certificate and a
notarization step. Do not paste certificates or passwords here — configure them in your
signing environment (Keychain / CI secret), then rebuild with
`desktop/scripts/release/build_release.js`, which records the actual signing classification
from `codesign` (unsigned / ad-hoc / developer-id) in the manifest.

**Impact:** blocks public distribution. Does NOT block a standalone engineering candidate or
internal use.

---

## Summary of release impact

- **Standalone verified source candidate:** ready now — no owner action required.
- **Statically verified packaged candidate:** ready now (source-bound DMG, contents verified).
- **Verified packaged release (OA-01):** needs your isolated packaged-launch authorization.
- **Universal product (OA-02..06):** needs a microphone, a second device, a Vantage instance,
  an AI Studio instance, and (OA-07) signing credentials.

None of the internal engineering is deferred to you; every item above is genuinely
external (hardware, credentials, or an authorization boundary).