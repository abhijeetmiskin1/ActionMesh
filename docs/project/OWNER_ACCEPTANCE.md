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
| Source | `main` @ `591157c`, recorded in `docs/project/release/ActionMesh-6.8.0-arm64.manifest.json` and `desktop/release/BUILD-MANIFEST-arm64.json` |
| Backend tests | **2807 passed, 19 skipped, 0 failed** (+1029 subtests) full suite; `tests/security` 226 passed |
| Desktop tests | 289/289 |
| Static analysis | ruff + mypy clean (150 files) |
| Artifact | `desktop/release/ActionMesh-6.8.0-arm64.dmg` — 154,935,548 bytes, sha256 `ab05ea11…4cfba391`, built from clean HEAD `591157c`; immutable per-build manifest, DMG-contents verified; `hdiutil verify` VALID; prior candidates archived under their own hashes |
| Packaged runtime | **launched and exercised** in an isolated profile (OA-01, B9): 26/26 — typed VoiceOS, approval via the real UI button, one OS-observed effect, `observed_state` verification, audit, restart persistence |
| Signing | **unsigned / ad-hoc** — no Developer ID on this machine |

Gates G01–G21 carry live/integration evidence; see `docs/V7_COMPLETION.md`. The items
below are what that file marks `BLOCKED_EXTERNAL`, plus the packaged-launch step under
DMG-only authorization.

---

## OA-01 — Packaged runtime acceptance  · ✅ DONE (B1–B2 authorized and run)

**Verified this pass:** launched the packaged candidate in an isolated temp profile through
`acceptance-launch.js` and drove a real lifecycle against its own backend:

- identity: `packaged:true`, bundled `actionmesh 0.2.0`, backend `ready`, authenticated
  handshake `ready`, renderer + project + goal-history stores hydrated;
- a project-scoped `keep_service_healthy` mission over a disposable local service;
- the service observed down → a `device.server.start` parked → **approved** → exactly one
  dispatch → `proc_0001` `verified:true` (observed_state) → service answered → verdict
  `met` → recovery receipt issued;
- **backend restart** kept the mission, receipt and project intact;
- **rejecting** a later parked repair performed no effect;
- **fail-closed** baseline: with no policy file the observation was denied and the mission
  reported `unknown` with that reason (no false success) — the app ships no operator
  policy surface, so the approval path was exercised by giving the *isolated* backend a
  policy file (B2), never the production app.

**Defects found and fixed in packaged acceptance:**
- receipts named no approval (`action_binding` omitted `action_id`); now bound;
- a redundant repair proposal could appear while an equivalent attempt was verifying;
  the coordinator now holds while a durable attempt is in progress (proven 16/16 live);
- `repairs` obscured reservation-vs-dispatch; mission detail now reports `dispatches`.
- The app now lets the operator point it at a policy file (Settings), so a normal user is
  not stranded at deny-all, and `/ready` + Settings explain the deny-by-default state.

**Still yours, not mine:** clicking through the live window yourself (PA-01..PA-11 as
mouse interaction) if you want a human-driven pass; the packaged runtime itself is proven.
The isolated staging is left in `$TMPDIR` (delete it when done: `rm -rf <staged dir>`).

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
- **Verified packaged release (OA-01):** ✅ done — launched and exercised in an isolated profile.
- **Universal product (OA-02..06):** needs a microphone, a second device, a Vantage instance,
  an AI Studio instance, and (OA-07) signing credentials.

None of the internal engineering is deferred to you; every item above is genuinely
external (hardware, credentials, or an authorization boundary).

---

## B3–B8 results (2026-12-03)

| # | Ran | Outcome |
|---|---|---|
| **B3** local model | Yes | Configured `openai_compatible` → `127.0.0.1:1234/v1`, model `mist-8b`, in the **real packaged UI**; Test Connection "connected"; backend `/voiceos/status` reports **`mode: ai_model`, provider `openai_compatible`, model `mist-8b`**. A real plan request returned structured `{actions, notes}`. **Two blocking defects found and fixed first** (below). |
| **B4** read Vantage/AI Studio interfaces | Yes (read-only) | Vantage (`~/AppData/Vantage`) and AI Studio (`~/AppData/Ai studio`) both present. **Contract mismatch found:** Vantage's `jarvis/interop/actionmesh.py` calls `GET /vantage/v1/discover` and `POST /vantage/v1/execute`; ActionMesh serves `/bridge/v1/contract` etc. Against the live ActionMesh backend, `/vantage/v1/discover` returns **404**, `/bridge/v1/contract` returns 200. Live execution therefore cannot work until one side's contract is adopted — a cross-repo decision, not something to change unilaterally. |
| **B5** isolated dev instances | No | Not started: B5's purpose is live Vantage↔ActionMesh interop, which the contract mismatch in B4 blocks even with a credential. Vantage's own `test_live_actionmesh_p9.py` is BLOCKED_EXTERNAL (needs an owner scoped credential). |
| **B6** microphone | Partial | A real input device is present (MacBook Pro Microphone). Physical capture + human audibility still needs an OS microphone grant and a person listening; not performed. |
| **B7** companion device | Blocked | `adb` is installed but no device is connected; no paired MeshLink device in this environment. |
| **B8** Accessibility | Not granted | The 3 accessibility tests skip with "no accessibility tree on this machine"; the TCC database is unreadable without Full Disk Access. Granting Accessibility is your decision in System Settings. |

### Defects found while running B3 (fixed)

1. **Bridge socket path exceeded the macOS limit.** An isolated profile under a long
   temp path pushed `provider-bridge.sock` past macOS's ~104-byte `sun_path` cap, so
   `listen()` failed `EINVAL`; the app silently fell back to the deterministic planner
   (no model calls). Fix: `bridgeSocketPath()` measures the **resolved** path and falls
   back profile → tempdir → `/tmp` (which resolves to the short `/private/tmp`). Verified:
   with a long profile the bridge now binds under `/tmp/actionmesh/` and the backend gets
   `ACTIONMESH_VOICEOS_LLM_PROVIDER=desktop`.
2. **`openai_compatible` sent `response_format: json_object`, which this LM Studio
   rejects (400).** Every real local inference failed `provider_unavailable`. Fix: retry
   once with `response_format: text` on that specific 400 (the JSON schema is already in
   the prompt, so the answer stays schema-directed). Verified end to end: `state: ok`,
   structured `{actions, notes}` from `mist-8b`.

Both are in source and committed. **Verified on the rebuilt packaged artifact** (`f4fd427`,
sha `94fa3e5`): `/voiceos/status` reports `mode: ai_model` / `openai_compatible` / `mist-8b`,
and a real `/voiceos/messages` turn recorded a **successful** model call (requests 1,
failures 0, 0.818s) whose answer was a real proposal — not the deterministic fallback.

## B9 — Packaged candidate re-acceptance (2026-12-04)

Ran against the rebuilt artifact `ActionMesh-6.8.0-arm64.dmg`
(SHA-256 `ab05ea11779e376793717e70f77a1befb2b7ee3bf17f5baacfd6475a4cfba391`, HEAD
`591157c`), extracted from the DMG and launched in a
disposable profile — never the installed app.

| Step | Result |
|---|---|
| Mount read-only, verify bundle, copy to `$TMPDIR` | PASS — `CFBundleIdentifier com.actionmesh.voiceos`, version 6.8.0, arm64, bundled Python 3.12.16 |
| Launch via `acceptance_harness.js` (packaged identity, bundled python, backend, renderer) | PASS |
| `/ready` deny-by-default before any policy | PASS (`configured=false`) |
| Real Settings form: save policy file + keep laptop agent on; restart backend | PASS (4 rules applied, agent `laptop-1` online) |
| Typed VoiceOS turn ("list files in .") | PASS — proposed `device.file.list`, **ran nothing** |
| HIGH-risk `device.files.create` | PASS — parked `waiting_permission`; real Approvals card; **Approve this action** dispatched |
| Effect on disk | PASS — exactly one file, exactly the requested bytes |
| Independent verification | PASS — `verified=true`, `method=observed_state`, provider `laptop`, `simulated=false` |
| Audit | PASS — chain verifies (17 records), run present |
| Restart persistence | PASS — record, audit chain and file survive |
| Shutdown | PASS — owned backend exited, debug port and backend port released |

26/26 checks. Full log evidence is reproducible by running
`node desktop/scripts/packaged-acceptance.js --app <ActionMesh.app> --profile <tmpdir>`.

**Follow-ups (owner-only, unchanged):** Developer ID signing/install; physical mic,
Accessibility and a real second device; the ≈8 GB temp cleanup; and a model admittable
by the AI Studio gateway for the three-product effect leg.

---

## Consolidated authorization request (select any — each is independent)

Nothing below is engineering I can do without you; each is an authorization, hardware, or
credential decision you control. **Preserving production is the default for every item**
unless you say otherwise.

| # | Authorization | What it enables | Touches |
|---|---|---|---|
| B1 | Launch the **isolated** staged candidate | ✅ **DONE** — packaged runtime acceptance run (OA-01) | a temp dir + `$TMPDIR` profile only |
| B2 | Use an isolated backend DB/config for that run | ✅ **DONE** — isolated profile DB + policy file; nothing touched production | a temp SQLite file |
| B3 | Connect the **already-installed** local model server (`127.0.0.1:1234`) | already verified (G06, 14/14) — this just confirms you want it used as the configured provider | loopback only; no cloud |
| B4 | Read the **documented interfaces** of the separate Vantage / AI Studio dev projects | prepare OA-05 / OA-06 adapters against real contracts | read-only; no prod change |
| B5 | Start **isolated dev instances** of Vantage / AI Studio | live three-product interoperability (OA-05/06) | isolated instances only |
| B6 | Use the **physical microphone** | OA-02 VoiceOS physical acceptance | mic permission you grant in System Settings |
| B7 | Use an **existing companion device** | OA-03 MeshLink physical acceptance | that device only |
| B8 | Grant **Accessibility** to the dev app | un-skips 3 OS-accessibility tests (OA-04) | your consent via System Settings |
| B9 | Install the verified release as the **production** app | production deployment (separate step, never implied by B1–B8) | replaces installed app — explicitly separate |

I will not enable Accessibility, microphone, Full Disk Access, or any OS consent on your
behalf, will not take paid API actions, and will not push or publish. Tell me which of
B1–B9 you approve and I will run exactly those; everything else stays as it is.
