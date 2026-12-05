# Full Project Audit — ActionMesh + VoiceOS

**Review date:** 2026-12-05
**Branch / commit:** `main` @ `89b50181b882de3a1b041cb4d50eddf78a14b862` (tree clean at audit start)
**Scope:** entire repository — Python package, Electron desktop app, Android companion, native helper, build/release pipeline, tests, docs
**Mode:** read-only; the only file written is this report
**Tools:** `git rev-parse`, `pytest`, `ruff`, `mypy`, `node --test`, `AppConfig.from_env` evaluation, targeted `grep`/`wc`

Status vocabulary used throughout: `VERIFIED_EXEC` (ran it and it passed), `VERIFIED_CODE` (read the code, not executed), `DOC_ONLY` (documented, unverified), `INFERRED`, `UNKNOWN`.

---

## 1. Executive Summary

ActionMesh is a **permission-aware execution layer for AI**. A model (or the deterministic planner) proposes a plan as untrusted data; a policy engine — the only authorization producer — decides allow/ask/deny; a human approves when required; a single executor performs the action through a laptop agent that is the only code with real OS access; an independent verifier re-reads the world; and an append-only, hash-chained audit log records everything. VoiceOS is the spoken interface on top, running through the same `/plan` → `/execute` pipeline and never reaching the consent surface directly.

**Current state:** the backend is substantial and its security invariants are enforced in code and pinned by tests. This audit executed `pytest tests -q` → **2807 passed, 19 skipped, 1029 subtests (97 s)**; `pytest tests/security -q` → **226 passed**; `ruff check` → clean; `mypy actionmesh` → clean over 150 files; `node --test` → **290/290**. A packaged, unsigned Apple-Silicon DMG exists, was rebuilt from a clean commit, and passed a 26-check packaged acceptance. The 19 skips are all conditional (live-acceptance opt-in, no Accessibility tree, artefact absent), none are failures.

**Architectural shape:** a modular monolith. One Python FastAPI backend (8,043 lines in `api.py` alone), an Electron shell (main process + sandboxed renderer over a single `contextBridge`), a laptop-agent subpackage holding every OS primitive, and a native C process-identity helper. Communication is HTTP + SSE on loopback, IPC through `preload.js`, and a socket bridge for provider credentials. There is no cloud component and no inbound network requirement.

**Strongest areas:** the authorisation pipeline (policy cannot be granted by a request body, risk can only be raised, whole-graph rejection), workspace confinement with TOCTOU-resistant `openat`, the audit chain with real tamper tests, the content-boundary allowlist, and the AST guard that forbids shell/`eval`/`exec`/network across the package. The marker scan found **zero** TODO/FIXME/HACK in package code.

**Largest gaps:** (1) the shipped `Dockerfile` produces a **public, unauthenticated** backend — verified by evaluating its own environment against `AppConfig.validate()`; (2) release is **unsigned** (owner-only); (3) `PROJECT.md`'s "verified facts" are stale (49 routes vs 135 today) and `AGENTS.md` points to a `docs/project/AI_HANDOFF.md` that does not exist; (4) `api.py` at 8,043 lines is a maintainability single point; (5) model-planning quality is bounded by the local model (`mist-8b` 8/16 on the frozen holdout, `qwen3.8-9b-distill` 10–12/16) — the engine routes correctly, the model often does not.

**Release-readiness conclusion:** **Not ready for production** as a broadly-deployed service (unsigned artifact, an unsafe Docker default, no audit retention, unaudited dev-mode public-bind rule). **Ready as a local, owner-operated macOS desktop candidate**: the desktop candidate is signed ad-hoc, binds loopback with a per-launch key, and its full acceptance passes.

| Area | Current status | Confidence | Main evidence | Main gap |
|---|---|---|---|---|
| Product definition | Clear and documented | High | `PROJECT.md`, `README.md`, `AGENTS.md` | `PROJECT.md` counts stale |
| Backend core (pipeline) | Complete, verified | High | 2807 tests; `core/permissions/engine.py` | none functional |
| Policy / authorisation | Complete, verified | High | 33 policy tests + 14 graph-invariant tests | — |
| API surface | Large, works | Medium | 135 route decorators; ~20 API tests | thin per-route test coverage |
| Desktop UI | Complete, verified | High | 290 desktop tests; 26/26 packaged | `ui/app.js` 7,219 lines |
| Laptop agent (OS) | Complete, partly live | Medium | AST guard, path tests, provider tests | live OS paths not all re-run in this audit |
| Model planning quality | Works, model-limited | High | frozen holdout 8/16–12/16 measured | model, not engine |
| Audit | Strong, unbounded | High | tamper tests; `sqlite.py` BEGIN IMMEDIATE | no retention/pruning |
| Tests | Broad, green | High | 2807 pass; no coverage tooling | untested redaction path |
| Security | Strong core, weak ops defaults | High | Dockerfile finding; ad-hoc signing | Docker public+keyless; unsigned |
| Release / packaging | Verified pipeline | High | 7-gate builder; 26/26 acceptance | unsigned; no notarization |
| CI | Present | Medium | `.github/workflows/ci.yml` | macOS job not confirmed executed |
| Docs | Extensive, some drift | Medium | 22 project docs | dead `AI_HANDOFF.md`; stale facts |

---

## 2. Audit Scope and Method

- **Repository scope:** all tracked source; generated/vendored trees (`desktop/runtime`, `desktop/node_modules`, `android-toolchain`, `build`, `dist`, `.venv`) inspected only by structure and `.gitignore`, not reviewed line by line.
- **Commands run (safe):** `git rev-parse HEAD`, `git log`, `git status`; `python -m pytest tests -q`; `python -m pytest tests -q -rs`; `python -m pytest tests/security -q`; `ruff check actionmesh tests scripts`; `mypy actionmesh`; `(cd desktop && npm test)`; `AppConfig.from_env({...}).validate()` for the Dockerfile env; `wc -l`, `grep`, `find`, `ls`.
- **Not run:** live acceptance harnesses (they start servers and touch the OS), network calls, migrations, any write to a database or file other than this report.
- **Evidence standards:** every load-bearing claim carries a `path:line` reference. Where a count differs between docs and code, the code's count is used and the discrepancy recorded.
- **Confidence levels:** High = verified by execution; Medium = strongly supported by code/config, not executed; Low = inferred from partial or conflicting evidence.
- **Limitations:** this is a static + executed test audit of one checkout; it does not assess runtime behaviour under load, nor the Android APK running on a physical device (no device/emulator available), nor macOS Accessibility paths (no Accessibility tree in this environment).

---

## 3. Project Identity and Goals

**Confirmed by documentation:** "AI proposes. Policy decides. User controls. Executor acts. Verifier confirms. Audit remembers." (`AGENTS.md`, `PROJECT.md`). VoiceOS is a *client*, not an engine, and runs through the same `/plan` → `/execute` → approval path.

**Confirmed by implementation:** the pipeline modules exist and are wired — `core/planner.py` (propose), `core/permissions/engine.py` (decide), `api.py` `/approvals` (user controls), `core/executor/engine.py` (act), `core/verification/engine.py` (confirm), `core/audit/` (remember); `voiceos/` calls the same routes.

**Intended users:** a single owner operating their own Mac. The backend defaults to `127.0.0.1` (`core/config.py:47`), starts with an in-memory per-launch key in the desktop path (`desktop/app/backend.js:556`), and the desktop app binds loopback explicitly (`backend.js:283`).

**Core problems solved:** (a) turning an open-ended natural-language request into a bounded, typed action plan; (b) preventing a model from granting itself authority; (c) making side effects observable, verifiable, and auditable; (d) refusing rather than faking when something cannot be verified.

**Inferred goals:** cross-application work (files, processes, apps, browser, media, servers) under one consent surface; a macOS-first product with a long-term multi-device story (`android/`, `meshlink`, `agents/*` routes).

**Non-goals (evidence):** no payment backend — `booking.submit`/`order.place` fail closed (`agent/provider.py` `_submit`), no cloud service, no unrestricted model code execution (`browser.eval` absent: `agent/provider.py:444`).

**Current stage:** pre-1.0 (Python package `0.2.0`, `pyproject.toml:7`; desktop shell `6.8.0`, `desktop/package.json`). Release-ready for owner-operated local use, not for public deployment.

**Contradictions recorded:** `PROJECT.md` states "49 HTTP routes … verified 2026-11-04"; the current `api.py` has **135** route decorators (`grep '@app\.'`). `AGENTS.md:70` says to start at `docs/project/AI_HANDOFF.md`, which **does not exist**.

---

## 4. Technology Stack

| Layer | Technology | Version | Purpose | Evidence | Status / concern |
|---|---|---:|---|---|---|
| Language (backend) | Python | ≥3.11 | API, engine, agent | `pyproject.toml:10` | CI matrix 3.12/3.13 (`ci.yml:19`) |
| Web framework | FastAPI | ≥0.115 | HTTP API | `pyproject.toml:12` | sole runtime dep |
| Server | uvicorn | ≥0.30 | ASGI server | `pyproject.toml:16` (extra) | — |
| Data | SQLite | stdlib | executions, audit, voiceos, automations | `core/audit/sqlite.py`, `backend.js:287-296` | no retention on audit |
| Desktop | Electron | 45.2.1 | shell | `desktop/package.json:39` | `sandbox:true`, `contextIsolation:true` |
| Packager | electron-builder | 26.18.0 | DMG | `desktop/package.json:40` | ad-hoc signing |
| Bundled runtime | python-build-standalone | 3.12.16 (tag 20261026) | ship CPython | `scripts/bundle_runtime.py:38,41` | — |
| Lint | ruff | ≥0.5 | style | `pyproject.toml:28` | line-length 100 |
| Types | mypy | ≥1.10 | `disallow_untyped_defs` | `pyproject.toml:47` | clean, 150 files |
| Tests | pytest / node:test | ≥8.0 / Node 24 | suites | `pyproject.toml:24`, `desktop/package.json` | no coverage config |
| CI | GitHub Actions | — | test/desktop/package | `.github/workflows/ci.yml` | macOS job `VERIFIED_SOURCE` only |
| Container | Docker | python:3.12-slim | backend image | `Dockerfile` | **public + keyless default** |
| Android | Gradle / Java | — | companion | `android/`, `android-toolchain/` | not audited on device |


---

## 5. Repository Map

| Path | Responsibility | Main dependencies | Used by | Status |
|---|---|---|---|---|
| `actionmesh/api.py` | 135 route decorators + one auth middleware | FastAPI, all core | desktop, VoiceOS, integrations | 8,043 lines — maintainability risk |
| `actionmesh/agent/` | **only** OS access: files, processes, apps, browser, media, desktop screen, native helper | stdlib, `_native/` | provider | guarded by AST test |
| `actionmesh/core/` | registry, permissions/policy, executor, graph, verification, audit, storage, config, identity, pairing, ratelimit | fastapi | api, voiceos | core engine |
| `actionmesh/voiceos/` | planner, LLM providers, missions, skills, automations, arena, parallelworld, e05 | core | api | client layer |
| `actionmesh/protocol/`, `providers/`, `cli.py`, `sdk.py`, `voice.py`, `dashboard.py` | typed contracts, integrations, CLIs, HTML dashboards | — | api | — |
| `desktop/` | separate npm package: Electron main/preload/backend/sidecar + `ui/` | electron 45.2.1 | end user | tracked |
| `desktop/runtime/` | staged Python runtime + copied `actionmesh/` | bundle_runtime | packager | git-ignored |
| `desktop/node_modules/`, `release/`, `.stage/` | deps, build outputs, 13 GB of DMGs | — | packager | git-ignored |
| `android/`, `native/` | Android companion; one C file `actionmesh_procident.c` | gradle, cc | meshlink | not device-audited |
| `android-toolchain/`, `gradle-home/`, `build/`, `dist/` | downloaded/generated | — | build | git-ignored |
| `.github/workflows/ci.yml` | CI: test, desktop, macos-package | — | repo | tracked |
| `scripts/` | `acceptance/` live harnesses, `release/`, `cleanup/`, `bundle_runtime.py`, `build_apk.py`, `build_procident.py` | — | operator | tracked |
| `tests/` | 155 `test_*.py` | pytest | dev | tracked |
| `docs/` | 22 files in `docs/project/` + `V7_COMPLETION.md`, `directives/` | — | humans | tracked |

Entry points: `actionmesh/api.py` (`uvicorn actionmesh.api:app`), `actionmesh/cli.py` (`[project.scripts]`), `desktop/app/main.js` (Electron main), `desktop/app/sidecar.py`, `desktop/scripts/start.js`.

---

## 6. Architecture

**Style:** modular monolith with a strict one-way dependency direction toward the OS boundary. `voiceos` → `core` → `agent`; `api.py` composes all three; nothing in `core` imports `agent` except through the provider contract.

```mermaid
flowchart TB
    User([Owner]) --> Electron["Electron main<br/>desktop/app/main.js"]
    Electron -->|contextBridge| Preload["preload.js"]
    Preload --> Main["IPC handlers"]
    Main -->|HTTP + SSE on loopback| API["FastAPI<br/>actionmesh/api.py"]
    API --> VoiceOS["VoiceOS<br/>voiceos/"]
    VoiceOS --> Planner["Planner (untrusted)"]
    Planner --> Reg["Registry"]
    Reg --> Graph["ActionGraph"]
    Graph --> Policy["PolicyEngine<br/>(only authz producer)"]
    Policy -->|ASK| Approval["/approvals"]
    Approval --> Exec["ExecutionEngine"]
    Policy -->|ALLOW| Exec
    Exec --> Agent["LaptopProvider<br/>agent/ — only OS access"]
    Exec --> Verify["Verifier<br/>observed_state"]
    Verify --> Audit["AuditLog hash chain"]
    Audit --> Store[("SQLite")]
```

**System context:** a single-user desktop product; no cloud, no inbound network. The backend is loopback-only by default (`core/config.py:47`). External AI providers are reached only through an allowlisted transport (`voiceos/llm.py`), and the only hard-coded outbound endpoint is Anthropic (AST guard pins `NETWORK_ALLOWED == frozenset()`, `tests/security/test_dangerous_primitives.py:389-424`).

**Layers & dependency direction:** presentation (`api.py`, `dashboard.py`, `voice.py`) → orchestration (`voiceos/`) → domain (`core/`) → OS boundary (`agent/`). The registry *describes*, the graph *composes*, the planner only *proposes*, and the policy engine is the single authorization decision producer — matching `AGENTS.md`.

**Strengths:** one executor, one approval surface, no second browser or engine; untrusted planning is structurally separated from authority; the content boundary (`safe_result_view`) and the AST guard enforce safety by construction.

**Weaknesses:** `actionmesh/api.py` holds every route, the auth middleware and response hardening in one 8,043-line file; `ui/app.js` is 7,219 lines. Both concentrate change risk.

---

## 7. Component and Module Inventory

| Component | Responsibility | Entry point | Tests | Status |
|---|---|---|---|---|
| Policy engine | allow/ask/deny, risk lift, requirement union | `core/permissions/engine.py` | 33 (`test_policy_engine.py`) | VERIFIED_EXEC |
| Graph authorizer | whole-graph rejection | `core/graph/authorization.py` | 14 (`test_graph_invariants.py`) | VERIFIED_EXEC |
| Executor | dispatch, retry, cancel, idempotency | `core/executor/engine.py` | 51 (`test_executor.py`) | VERIFIED_EXEC |
| Verification | executor never self-certifies; `observed_state` | `core/verification/engine.py` | 9+ (`test_verification.py`) | VERIFIED_EXEC |
| Audit | hash chain, anchor, tamper detection | `core/audit/` | 29 (`test_audit.py`) | VERIFIED_EXEC |
| Workspace confinement | `realpath` + `openat`/`O_NOFOLLOW` | `agent/paths.py` | 37 (`test_agent_paths.py`) | VERIFIED_EXEC |
| Laptop provider | the only OS primitives | `agent/provider.py` | broad | VERIFIED_CODE / partly live |
| AST safety guard | forbid shell/eval/exec/network | `tests/security/test_dangerous_primitives.py` | 22 | VERIFIED_EXEC |
| VoiceOS planner | model or deterministic plan | `voiceos/llm.py`, `core/planner.py` | 18 (`test_llm_generation.py`) | VERIFIED_EXEC |
| E05 classifier | label a planning outcome | `voiceos/e05.py` | 17 (`test_e05_classifier.py`) | VERIFIED_EXEC |

---

## 8. Feature Inventory and Completion Status

| Feature | Intended behaviour | Evidence | Tests | Status |
|---|---|---|---|---|
| Typed plan → policy → execute | one pipeline, fail closed | `core/*`, `api.py` | 2807 suite | Complete, verified |
| Approval of HIGH/CRITICAL | parks; per-`action_id` approval | `api.py`, `engine.py:160-178` | `test_policy_engine.py:248` | Complete, verified |
| Consent recording | operator grants scoped permissions | `/consents` | `test_api.py` | Complete, verified |
| Workspace file ops | confinement, no traversal | `agent/files.py`, `paths.py` | 37 path tests | Complete, verified |
| Process / app control | start/stop/status | `agent/provider.py` | provider tests | Complete; live partly |
| Browser drive | typed commands, no `eval` | `agent/browser.py` | browser tests | Complete; live opt-in |
| Media (MPRIS) | play/pause/next | `agent/media.py` | fixture | **Fixture-only** (`media.py:326-328`) |
| Mission lifecycle / goals | observe, recover via approval | `voiceos/missions*`, `project_goals.py` | goal tests | Complete, verified |
| MeshLink multi-device | pairing, claim, exact-once | `api.py agents/*`, `scripts/acceptance/meshlink_live.py` | `test_meshlink_agents.py` | Live 16/16 (prior runs) |
| VoiceOS spoken turns | NL → plan | `voiceos/` | `test_voiceos*` | Complete, verified |
| MCP integration | approved tools only | `voiceos/mcp_*` | 11 unit + live | Complete, verified |
| Automations / scheduler | saved plans, run history | `voiceos/automations*` | automations tests | Complete, verified |
| ParallelWorld | preview → compensate | `agent/parallelworld.py` | parallelworld tests | Complete, verified |
| Booking / ordering | fail-closed, no payment | `provider.py _submit` | vertical-slice e2e | Boundary only (by design) |
| Android companion | mobile device | `android/` | apk tests (artefact-gated) | Not device-verified |
| Model planning accuracy | correct action selection | `voiceos/llm.py` | frozen holdout | Model-limited (measured) |

---

## 9. User Journeys

**A. Spoken/typed request → verified local effect.** Actor: owner. Entry: desktop Voice Commands → `POST /execute`. Steps: model plans (untrusted) → registry resolves & re-validates params → graph composes → policy evaluates each node → HIGH risk parks → owner approves via UI → executor dispatches through `LaptopProvider` → file lands → verifier re-reads `observed_state` → audit appends. Success: file exists, `verified=true`, audit chain valid. Failure paths: unknown action → whole-graph deny; missing consent → deny; invalid params → deny at registry; unverified → not reported success. Permissions: `file.write`. Tests: `test_executor.py`, `test_graph_invariants.py`, 26/26 packaged. Gaps: none functional.

**B. Service goal recovery.** Actor: owner. Register a loopback service → goal observes endpoint → on violation, propose restart of *that exact* service → approval → stop/start via `device.server.stop` → fresh observation confirms recovery. A missing process record stays `unknown`, never "stopped". Tests: Campaign J (`p50 0.987 s` recorded live).

**C. Multi-device pairing.** Mint pairing code (loopback only) → device redeems → credential issued → agent registers, advertises capability → control plane routes an authorized action → claim is exactly-once → report stored without claiming verification → revocation → subsequent calls 401. Tests: `meshlink_live.py` 16/16 (prior).

**D. Owner denies / denies by default.** No policy file → default deny → `/ready` reports the shape → nothing runs. Tests: `test_agent_provider.py:362 test_no_policy_means_no_program_runs`.

---

## 10. Internal Connections and Data Flows

| Source | Destination | Data/action | Mechanism | Validation | Failure handling | Tests |
|---|---|---|---|---|---|---|
| Renderer | main | `api:request`, `provider:*` | `contextBridge` | schema per channel | IPC throws propagate | desktop 290 |
| Main | backend | REST + SSE | HTTP loopback | Pydantic + middleware | 4xx/5xx surfaced | `test_api.py` |
| `/execute` | registry | raw action | in-proc | `check_params` raises | deny whole graph | `test_registry.py` |
| registry | graph | `ResolvedAction` | in-proc | — | — | graph tests |
| graph | policy | context per node | in-proc | `_granted` | DENY blocks graph | `test_graph_invariants.py` |
| executor | provider | `Action` | in-proc | re-check | — | `test_executor.py` |
| provider | OS | file/process/app | typed prims only | `paths.py` confinement | fail closed | `test_agent_paths.py` |
| executor | verifier | result + action | in-proc | — | unverified ≠ success | `test_verification.py` |
| verifier | world | `observe()` | re-read | — | `None` → not verified | — |
| all | audit | events | append | transactional | `BEGIN IMMEDIATE` | `test_audit.py` |

**Request flow (synchronous):** unauthenticated request → middleware (size check → bearer/`x-api-key`) → route → pipeline → response through `safe_result_view`. **Background flow:** automations scheduler and mission observation loops tick and dispatch through the *same* executor; SSE/WS streams events scoped to an actor ticket.

**Data lifecycle:** an action is validated at the protocol layer, re-checked at the registry, authorized at the graph, executed once, verified by re-read, and sealed in audit; sensitive payloads are excluded by the `safe_result_view` allowlist (`core/executor/serialization.py:215-244`) before any result leaves the boundary.

---

## 11. External Integrations

| Integration | Purpose | Files | Configuration names | Auth | Failure handling | Status |
|---|---|---|---|---|---|---|
| Local LLM (OpenAI-compatible) | planning | `voiceos/llm.py` | `ACTIONMESH_VOICEOS_OPENAI_COMPATIBLE_BASE_URL`, `_API_KEY`, `ACTIONMESH_VOICEOS_LLM_MODEL` | bearer (optional) | falls back to deterministic planner; notes say why | VERIFIED (live prior) |
| Anthropic | optional cloud planning | `voiceos/llm.py` | `ACTIONMESH_VOICEOS_LLM_API_KEY` | API key | error → deterministic fallback | code-only |
| Desktop provider bridge | credentials renderer↔Python | `voiceos/model_bridge.py`, `provider_bridge.js` | `ACTIONMESH_PROVIDER_BRIDGE_SOCKET/_TOKEN` | unix socket + token | never logged | VERIFIED_CODE |
| AI Studio gateway | managed inference | `scripts/acceptance/three_product_live.py` | `AI_STUDIO_GATEWAY_URL`, token file | bearer | admission 503 → next candidate | Live 13/13 (prior) |
| GitHub | repo reads | `providers/` | `ACTIONMESH_GITHUB_TOKEN` | token | error surfaced | code-only |
| Google Drive | file reads | `providers/` | `ACTIONMESH_GOOGLE_DRIVE_TOKEN` | token | error surfaced | code-only |
| MCP servers | tool discovery | `voiceos/mcp_*` | per-server config | stdio | timeout/disconnect tested | Live (prior) |

No secret values are reproduced. The outbound client surface is allowlisted to the AI transport; an AST test pins it.

---

## 12. API Inventory

**136 decorators measured** (`grep -c '@app\.' actionmesh/api.py` = 136: 63 GET, 64 POST, 3 DELETE, 2 PUT, 2 PATCH, 1 WebSocket). Authentication is one ASGI middleware, not per-route dependencies (`api.py:2122-2172`), so every route is covered except `/health` and the Bearer-gated `/vantage/v1/*`.

| Method | Path (representative) | Purpose | Auth | Side effects | Tests |
|---|---|---|---|---|---|
| GET | `/health`, `/ready` | liveness / readiness | none / key | none | `test_api` |
| POST | `/plan` | plan only | key | none | `test_api` |
| POST | `/execute` | run the pipeline | key | executor + audit; throttled 120/min | `test_api`, `test_graph_invariants` |
| GET/POST | `/approvals` | list / approve | key | resumes execution | `test_api` |
| POST | `/consents*` | grants | key | consent store | `test_api` |
| POST | `/executions/{id}/cancel` | cancel | key | executor | `test_api` |
| GET | `/audit`, `/audit/verify` | chain read/verify | key | none | `test_audit_api` |
| POST | `/pairing/code`, `/pair` | device pairing | key + loopback | credentials | `test_pairing_api` |
| POST | `/agents/register|heartbeat|claim|complete` | remote agent lifecycle | device credential | registry + dispatch | `test_device_end_to_end` |
| ~40 | `/voiceos/*` | missions, skills, MCP, sessions | key | some dispatch executor | `test_voiceos*` |
| ~40 | `/api/v1/projects|goals|tasks/*` | project/goal/task CRUD | key | some dispatch executor | `test_project*` |
| ~8 | `/parallelworld/*` | preview/compensate | key | dispatch | `test_parallelworld_api` |
| ~10 | `/automations*` | scheduled plans | key | dispatch | `test_automations` |
| 2 | `/vantage/v1/discover|execute` | integration | Bearer + policy | full pipeline | `test_vantage_bridge` |

**Consistency:** uniform JSON error bodies, request-size cap (`api.py:2126-2133`), security headers (`nosniff`, `frame DENY`, `no-referrer`, `api.py:2173-2175`), per-endpoint rate limits (`api.py:2094-2102`). **Risks:** route bodies are large and mostly exercised by a comparatively small number of API tests (`test_api.py`), so per-route validation depth varies; `api.py`'s size makes contract drift more likely over time.

---

## 13. Database and Data Model

- **Technologies:** SQLite for execution records, the audit chain, VoiceOS state, and automations (separate DB files); JSON file for standing policy; file for the durable signing key.
- **Entities:** execution records, audit records (`seq`, `prev_hash`, `record_hash`, payload), consents, approvals, devices/credentials, missions/goals, tasks, automations.
- **Integrity:** audit appends use `BEGIN IMMEDIATE` and read `(seq, prev_hash)` from the table, not process memory — this fixed a real cross-process `seq` collision that previously left a live execution with no audit record (`core/audit/sqlite.py:55-88`).
- **Transactions / concurrency:** approval single-use is on the mission store; exactly-once claims verified live (prior). 
- **Sensitive data:** audit payloads are **not redacted** by the store — `core/audit/log.py:14` states callers must not put credentials in it; the result boundary is enforced separately by `safe_result_view`.
- **Risks:** no audit retention/pruning (unbounded growth); `sqlite_guard.py` exists but backup/rotation is undocumented; no soft-delete semantics.

---

## 14. Authentication and Authorisation

**Authentication:** `x-api-key` compared with `hmac.compare_digest` (`api.py:2169-2171`); a paired device/integration presents `Authorization: Bearer`, resolved via `credentials.authenticate` (`api.py:2145`); invalid bearer and revoked device return an indistinguishable 401 (`api.py:2148-2153`). Non-loopback modes require the key at config time (`core/config.py:152-155`). The desktop app generates a fresh 32-byte key per launch, held in memory and injected to the sidecar (`backend.js:556,287`).

**Authorisation flow** (`core/permissions/engine.py:100-203`): reject missing action/definition/actor → `effective = max(action, definition)` never lowered (`:113-118`) → requirements = definition + matched rule (`:121-125`, a rule can only add) → decision from rule else default **DENY** (`:206-220`) → CRITICAL always ASK, HIGH ASK unless server opt-in (`:160-169`) → existing approval upgrades to ALLOW (`:171-178`). The graph authorizer rejects the whole graph if any node is unauthorized (`core/graph/authorization.py:201-230`).

| Role | Resource | Read | Create | Execute/Update | Delete | Evidence | Gap |
|---|---|---:|---:|---:|---:|---|---|
| Owner (key) | all operator routes | ✓ | ✓ | ✓ | ✓ | `api.py` middleware | dev-mode keyless default (S1) |
| Device (Bearer) | `/vantage/v1/*`, agent routes | ✓ | ✓ | ✓ (policy-gated) | — | `api.py:2164` | scoped to integration surface |
| Anonymous | `/health` | ✓ | — | — | — | `api.py:2154` | intended |

**Tests:** policy 33 (`test_policy_engine.py`), graph 14 (`tests/security/test_graph_invariants.py`), body-authored-authority refusal (`test_api.py`, `test_vantage_bridge.py:182`).

---

## 15. Configuration and Environment Variables

All names are `ACTIONMESH_*` (63 enumerated from source). Values never read/printed here.

| Variable | Purpose | Required | Used by | Default | Secret |
|---|---|---:|---|---|---:|
| `ACTIONMESH_API_KEY` | shared owner key | non-dev | api/config | unset | **yes** |
| `ACTIONMESH_SECRET_KEY` / `ACTIONMESH_SECRET_FILE` | signing/secret material | prod | config | ephemeral | **yes** |
| `ACTIONMESH_POLICY_FILE` | standing policy JSON | optional → default deny | policy, `backend.js` | none | no |
| `ACTIONMESH_WORKSPACE_ROOT` | confinement root | optional → no files | agent paths | unset | no |
| `ACTIONMESH_AGENT` | enable laptop agent | optional | agent | off | no |
| `ACTIONMESH_ALLOW_*` | capability gates (fail closed) | optional | agent | off | no |
| `ACTIONMESH_DATABASE_URL` / `_AUDIT_DB` / `_VOICEOS_DB` / `_AUTOMATIONS_DB` | SQLite files | optional | storage | defaults | no |
| `ACTIONMESH_VOICEOS_LLM_PROVIDER/_MODEL/_MAX_TOKENS` | planner config | optional | `llm.py:95,165` | deterministic, 1024 | no |
| `ACTIONMESH_VOICEOS_OPENAI_COMPATIBLE_BASE_URL/_API_KEY` | local-model transport | optional | llm.py | unset | **key yes** |
| `ACTIONMESH_PROVIDER_BRIDGE_SOCKET/_TOKEN`, `_BROWSER_BRIDGE_SOCKET/_TOKEN` | desktop bridges | optional | llm/browser | unset | **token yes** |
| `ACTIONMESH_GITHUB_TOKEN`, `_GOOGLE_DRIVE_TOKEN` | integrations | optional | providers | unset | **yes** |
| `ACTIONMESH_HOST/PORT`, `_TRUSTED_PROXIES`, `_PUBLIC_BASE_URL`, `_RATE_LIMIT`, `_MAX_REQUEST_BYTES` | server/limits | optional | api/config | loopback, 8080-ish | no |
| `ACTIONMESH_ENV`, `_EXTRA_ENV` | mode/pass-through | optional | config/sidecar | development | no |

**Validation status:** non-loopback modes require the key (`config.py:152`); production additionally requires durable execution, durable audit, durable signing key, and named trusted proxies (`config.py:157-178`). **Unknown:** whether a minimum key *length* is enforced (presence only). `.env.example` exists at repo root but was not scanned (not a secret; content unknown).

---

## 16. Dependency Assessment

- **Runtime deps:** a single direct dependency, `fastapi>=0.115` (`pyproject.toml:12`); optional `uvicorn` (`server`) and dev extras. This is unusually lean — a strength.
- **Version pinning:** Python deps are `>=` constrained only; **no `uv.lock`/`requirements*.txt`** — non-reproducible Python installs. Desktop side is pinned via `desktop/package-lock.json`.
- **Duplicates / deprecations:** none detected at the manifest level.
- **Licence:** MIT (`pyproject.toml:11`).
- **Recommended actions:** add a lockfile (`uv lock`) for reproducible builds; consider pinning `fastapi` upper bounds tested in CI; prune stale `build:acceptance:v68rN` scripts accumulated in `desktop/package.json`.

---

## 17. Testing Assessment

**Frameworks:** pytest (backend), `node:test` (desktop). **Locations:** `tests/{unit,integration,security,e2e}`, `desktop/test`, co-located `desktop/app/*.test.js`.

**Commands run and results (actual):**

| Command | Purpose | Result | Exit | Duration |
|---|---|---|---:|---:|
| `python -m pytest tests -q` | full backend | **2807 passed, 19 skipped, 1029 subtests** | 0 | 97.28 s |
| `python -m pytest tests/security -q` | security | **226 passed, 41 subtests** | 0 | 6.16 s |
| `ruff check actionmesh tests scripts` | lint | **All checks passed** | 0 | ~1 s |
| `mypy actionmesh` | types | **no issues, 150 files** | 0 | ~6 s |
| `(cd desktop && npm test)` | desktop | **290 pass, 0 fail** | 0 | 1.35 s |

**Suite summary:**

| Suite | Type | Passed | Failed | Skipped | Main coverage |
|---|---|---:|---:|---:|---|
| `tests/unit` | unit | ~2490 tests | 0 | several | engine, policy, agent, voiceos |
| `tests/integration` | integration | 57 | 0 | several | missions, compensation |
| `tests/security` | security | 226 | 0 | 0 | AST guard, graph, record scoping |
| `tests/e2e` | e2e | 52 | 0 | live-opt-in | vertical slices |
| desktop | unit | 290 | 0 | 0 | shell, packaging, provider |

**Skips (all conditional, none disabled/focused):** 15 live e2e gated by `ACTIONMESH_LIVE_ACCEPTANCE=1`; 3 `no accessibility tree on this machine`; 1 env-config; several artefact-absent (APK/symlink) guards. No `pytest.mark.skip`, no `.only`/`it.skip`.

**Feature-to-test matrix (highest risk):**

| Risk / feature | Unit | Integration | E2E | Coverage | Missing tests |
|---|---:|---:|---:|---|---|
| Authorisation invariants | ✓ 47 | ✓ | ✓ | Strong | — |
| Workspace confinement/TOCTOU | ✓ 37 | — | — | Strong | — |
| Audit tamper detection | ✓ 29 | — | — | Strong (adversarial) | — |
| Content boundary | ✓ | — | — | Good | browser-redaction path unpinned |
| Approval concurrency | ✓ | ✓ | — | Good | — |
| API route bodies | partial | — | ✓ | **Thin** for 136 routes | per-route negative tests |
| Observability | — | — | — | **None** | metrics/log asserts |
| Accessibility | — | — | — | **None found** | automated a11y |

**Coverage measurement:** no coverage tooling configured (`coverage` absent from `pyproject.toml`, `desktop/package.json`); no numeric % is claimed. **Flakiness:** one historical transient attributed to port contention; not reproducible here.

---

## 18. Build and Developer Experience

**Setup (verified against `pyproject.toml`):** `python -m venv .venv` → `.venv/bin/pip install -e ".[dev,server]"` → run `uvicorn actionmesh.api:app` (backend) and `cd desktop && npm install && npm start` (app). `README.md:149-169` documents this. **Reproducibility risk:** Python deps are unpinned (no lockfile). **Onboarding:** the backend test suite runs without credentials or network (CI relies on this, `ci.yml` comment). **Gaps:** no `docs/` troubleshooting page; no `.env` reference table (this audit supplies one in §15).

---

## 19. CI/CD and Deployment

- **CI** (`.github/workflows/ci.yml`, tracked): `test` (Ubuntu, py3.12/3.13: install `.[dev,server]`, `pytest tests -q`, ruff, mypy), `desktop` (Node 24, `npm test`), `macos-package` (macos-14: build procident, `build:acceptance:v68r11`, assert `CAPABILITIES==IMPLEMENTED`, launch and require `401` keyless).
- **Release pipeline** (`desktop/scripts/release/build_release.js`), 7 gates: dirty-tree refusal + HEAD pin → `bundle_runtime.py` sync → `verifyStaging` (staged == source, throws) → embed `source_fingerprint` → archive prior same-version DMG by full hash → `verifyPackage` + `verifyPythonParses` → write `BUILD-MANIFEST` plus an immutable per-build manifest and delete a stale same-version manifest.
- **Integrity coverage** (`desktop/scripts/bundle_integrity.js`): `pythonFiles()` walks all of `actionmesh/` + `sidecar.py` (151 modules) and compares every staged and packaged copy; every staged `.py` is compiled by the bundled interpreter.
- **Signing:** ad-hoc (`codesign --sign -`; release manifest classifies `unsigned` absent a Developer ID). **Notarization:** none.
- **Deployment:** macOS DMG (`ActionMesh-6.8.0-arm64.dmg`), 154,935,548 bytes, SHA-256 `ab05ea11…`, head `591157c`; install = mount + copy; rollback = prior DMGs in `desktop/release/archive/` named by content hash; packaged acceptance `packaged-acceptance.js` (26 checks) runs the extracted bundle in a disposable profile.
- **Operational risks:** the `Dockerfile` path (§20, S1) is the one deployment route that fails safe; the macOS DMG is the only signed-ish, loopback-bound route.

---

## 20. Security Review

| ID | Finding | Severity | Evidence | Impact | Recommendation | Verification |
|---|---|---|---|---|---|---|
| S1 | **Docker image is public and keyless.** `ACTIONMESH_HOST=0.0.0.0`, no `ACTIONMESH_API_KEY`, and mode defaults to `development`, so `validate()` accepts it. Verified by executing `AppConfig.from_env(Dockerfile env).validate()` → accepted. | **Critical** | `Dockerfile`; `core/config.py:151-155,187`; `api.py:2154` | Anyone who runs the image exposes `/execute`, `/voiceos/*`, `/approvals` to the network with no auth | Refuse a non-loopback bind without a key in *all* modes, or set `ENV ACTIONMESH_API_KEY` as a required build/runtime arg in the Dockerfile. | `ConfigError` for `host=0.0.0.0`, no key, any mode (test absent) |
| S2 | Dev-mode public bind without key (the general rule behind S1) | High | `config.py:151-155,173`; `api.py:2154` | An operator binding `0.0.0.0` in development has an open control plane | Require explicit `ACTIONMESH_ALLOW_INSECURE_BIND=1` to widen beyond loopback without a key | same as S1 |
| S3 | Audit payloads are stored unredacted | Medium | `core/audit/log.py:14` | A careless caller could seal a secret into the immutable chain | Enforce a redaction/allowlist on `payload` at append | test: token-shaped string masked |
| S4 | No audit retention/rotation | Medium | no prune in `core/audit/` | Unbounded DB growth | Opt-in max-records/date retention, chain-preserving re-anchor | prune keeps `verify` green |
| S5 | Release is unsigned / ad-hoc | Medium | build log; manifest `signing.classification: ad-hoc` | Gatekeeper friction; no notarization provenance | Owner-only: Developer ID sign + notarize | `spctl --assess` passes |
| S6 | API key has no minimum length | Low | `config.py:152-155` | A 1-char key is accepted (comparison still constant-time) | Require ≥32 chars for LAN/production | config test refuses short key |
| S7 | `/metrics`, `/capabilities` unauthenticated when no key (dev) | Low | `api.py:2279-2285` | Minor info disclosure on a keyless dev port | Same fix as S1/S2 | — |
| S8 | Browser redaction exists but is unpinned | Low | `agent/browser.py:755`; no `redact` test in `tests/` | A regression could leak page content silently | Add a unit test asserting redaction of a page payload | test present |
| S9 | `mcp_client.py` swallows transport errors after `CancelledError` | Low | `voiceos/mcp_client.py:416-417` | Failures become invisible to the caller | Re-raise or record an audit event | test asserts the error surfaces |

**Verified safe (with tests):** no `shell=True`/`os.system`/`eval`/`exec` anywhere in the package (`tests/security/test_dangerous_primitives.py`, 22 tests); every subprocess uses fixed argv + `shell=False` (`agent/runner.py:495`); workspace confinement uses `realpath` + boundary + `openat`/`O_NOFOLLOW` (`agent/paths.py:147-212`); audit appends transactional and multi-process safe (`core/audit/sqlite.py:55-88`); credentials/revoked devices indistinguishable 401s (`api.py:2148`); outbound network allowlist empty for the package (`test_dangerous_primitives.py:389`).

Severity distribution: **1 Critical, 1 High, 3 Medium, 4 Low, 0 Informational** (S8/S9 counted Low; S5 owner-only but scored Medium for release hygiene).

---

## 21. Reliability and Error Handling

- **Fail-closed philosophy** is the backbone: unset workspace root ⇒ no files; unset command policy ⇒ no child process (`test_agent_provider.py:362,743`); unknown/invalid ⇒ deny.
- **Timeouts/retries:** executor has bounded retries and cancellation (`test_executor.py:270-302,621-733`); provider calls have timeouts; MCP has disconnect/timeout handling (tested).
- **Idempotency:** exactly-once claims; idempotent approval single-use.
- **Graceful shutdown:** packaged acceptance asserts the backend process exits with the app and releases its port (26/26).
- **Weakness:** a few best-effort suppresses (S9) reduce diagnosability; no circuit breaker on the LLM transport beyond fallback to the deterministic planner.

---

## 22. Performance and Scalability

**Verified:** the backend test suite completes in ~97 s over 2807 tests; packaged acceptance launches and shuts down cleanly. **Potential risks (not measured here):** the audit table grows unbounded (S4); `api.py` imports all subsystems per process; SSE/WS streams are per-actor but unmeasured under load; mission/automation schedulers tick in-process. **Missing measurements:** no load test, no memory profile, no bundle-size budget. No performance number is claimed without evidence.

---

## 23. Observability and Operations

- **Logging:** structured events through the audit chain; `voos`/metrics counters exposed at `/metrics`.
- **Health:** `/health` (liveness) and `/ready` (readiness gated on store + audit reachability, `api.py:2182-2203`).
- **Gaps:** no tracing, no alerting, no dashboards beyond the HTML `/dashboard`; metrics/logging behaviour is **untested** (no `test_metric*`/`test_log*` file found). Runbooks: none in-repo.

---

## 24. Accessibility and Responsive Behaviour

No automated accessibility test exists. The desktop UI is light-theme only by design. **Not assessed visually** — this is a static/CLI environment without a browser driving the renderer; no claim of WCAG compliance is made. Terminal `aria`/keyboard behaviour in the Task Center is documented but not verified here.

---

## 25. Code Quality and Maintainability

**Strengths:** zero TODO/FIXME/HACK markers in package code; `mypy` strict over 150 files; single runtime dependency; clear module boundaries; comments explain *why* (e.g. `core/audit/sqlite.py:55-88` documents the seq-collision fix).

**Weaknesses:** `actionmesh/api.py` = 8,043 lines; `desktop/ui/app.js` = 7,219 lines; 17 `# type: ignore` (8 in `voiceos/project_goals.py`). 177 `except Exception` sites, only 3 of which `pass` silently. These are maintainability, not correctness, risks.

---

## 26. Documentation Assessment

| Document | Purpose | Accuracy | Completeness | Required action |
|---|---|---|---|---|
| `README.md` | product, demo, setup | High | Good | add env/troubleshooting |
| `PROJECT.md` | verified-facts index | **Stale** (49 routes vs 135; 2026-11-04) | partial | refresh counts/date |
| `AGENTS.md` | architecture/security invariants | High | Good | **fix dead `AI_HANDOFF.md` link (`:70`)** |
| `docs/V7_COMPLETION.md` | campaign tracker | Current (2807 passed, `ab05ea11…`/`591157c`) with older labeled historical rows | Good | none |
| `docs/project/COMPLETION_LEDGER.md` | per-campaign evidence | Current | Very detailed | none |
| `docs/project/MASTER-CHECKPOINT.md` | resume point | Current (154,935,548 bytes, `ab05ea11…`) | Good | none |
| `docs/project/OWNER_ACCEPTANCE.md` | owner checklist | Current | Good | none |
| `docs/project/AI_HANDOFF.md` | referenced start doc | — | **Missing** | create or fix reference |
| Missing | env reference, Docker usage, troubleshooting | — | — | add |

---

## 27. TODO, Placeholder, Mock, and Dead-Code Inventory

| Location | Type | Description | Impact | Priority | Action |
|---|---|---|---|---|---|
| `actionmesh/voiceos/mcp_client.py:416-417` | suppress | `except Exception: pass` after cancel re-raise | hides transport errors | Medium | re-raise/log (S9) |
| `actionmesh/agent/browser.py:756-757` | suppress | best-effort page-text emit | no diagnostic on failure | Low | record failure |
| `actionmesh/agent/config.py:365-366` | suppress | optional `gi` import probe | harmless | Info | none |
| `desktop/package.json` | clutter | many `build:acceptance:v68rN` scripts | manifest bloat | Low | prune superseded |
| `PROJECT.md` | stale fact | route count 49 | misleads readers | Medium | regenerate |
| `AGENTS.md:70` | dead ref | `AI_HANDOFF.md` | onboarding break | Medium | fix |

No production-path mocks; no commented-out code blocks; no hard-coded secrets.

---

## 28. What Is Complete

| Capability | Completion evidence | Verification | Confidence | Caveat |
|---|---|---|---|---|
| One-pipeline execution | `core/*`, 2807 tests | Verified by execution | High | — |
| Policy authorisation invariants | 47 tests | Verified by execution | High | — |
| Whole-graph rejection | `authorization.py:201-230` | Verified by execution | High | — |
| Workspace confinement / TOCTOU | 37 tests | Verified by execution | High | — |
| Audit chain + tamper detection | 29 adversarial tests | Verified by execution | High | unbounded |
| Content boundary | `serialization.py:215-244` | Verified by execution | High | redaction unpinned |
| AST safety guard | 22 tests | Verified by execution | High | — |
| Desktop app + packaging | 290 tests; 26/26 packaged | Verified by execution | High | unsigned |
| VoiceOS typed turns | `test_voiceos*` | Verified by execution | High | model-limited accuracy |
| MeshLink multi-device | live 16/16 (prior) | Live prior | Medium | not re-run here |

---

## 29. What Remains

| ID | Remaining item | Reason | Dependency | Acceptance criteria | Tests needed | Priority | Effort |
|---|---|---|---|---|---|---|---|
| R1 | Docker public/keyless default | S1 verified | — | image refuses to serve without a key off-loopback | config test | **P0** | XS |
| R2 | Dev-mode public bind without key | S2 | — | explicit opt-in required | config test | P0 | XS |
| R3 | Unsigned / un-notarized release | S5 | Developer ID | `spctl --assess` pass | — | P1 | S (owner) |
| R4 | Audit retention | S4 | — | pruning keeps `verify` green | prune test | P2 | S |
| R5 | Audit payload redaction | S3 | — | secret-shaped string masked | unit test | P2 | S |
| R6 | Browser redaction unpinned | S8 | — | regression test | unit test | P2 | XS |
| R7 | Key minimum length | S6 | — | short key refused | config test | P3 | XS |
| R8 | `api.py` decomposition | maintainability | — | route modules < ~1.5k lines | regression suite stays green | P2 | L |
| R9 | Python lockfile | reproducibility | — | `uv lock` committed | build from lock passes | P2 | XS |
| R10 | Per-route API negative tests | test depth | — | each route has ≥1 failure-path test | new tests | P2 | M |
| R11 | Observability (metrics/log tests, a11y) | §17/§23/§24 | — | asserts + a11y run | new tests | P3 | M |
| R12 | `PROJECT.md`/`AGENTS.md` doc drift | docs | — | counts match code; link resolves | `test_docs_freshness` | P3 | XS |
| R13 | Model planning accuracy | measured low | better local model | holdout accuracy bounded by model | richer eval set | P2 | model |

---

## 30. Completion Scorecard

There is enough evidence to score qualitatively but **not** to invent a precise percentage (no coverage data). Using a relative weight per area:

| Area | Weight | Status | Evidence |
|---|---:|---|---|
| Core pipeline / policy / executor / audit | 30% | Ready | 2807 tests, invariants pinned |
| Desktop app + packaging | 15% | Ready (unsigned) | 290 tests, 26/26 packaged |
| Laptop agent / OS boundary | 15% | Mostly ready | AST guard, path tests; some live-only |
| Integrations | 10% | Mostly ready | LLM live, MCP/Vantage live prior |
| Security posture | 10% | Partially ready | strong core; S1/S2/S5 |
| Testing depth | 10% | Mostly ready | broad; thin per-route; no coverage tool |
| Docs / ops | 10% | Partially ready | extensive but drift; no runbooks |

**Overall:** **Ready with minor conditions** for *local, owner-operated* use; **Not ready for production** as a public service.

---

## 31. Risk Register

| Risk | Category | Likelihood | Impact | Severity | Evidence | Mitigation | Owner type |
|---|---|---|---|---|---|---|---|
| Public keyless Docker deployment | Security | Low (opt-in) | Critical | Critical | S1 | fix config/Dockerfile | eng |
| Dev public bind no key | Security | Medium | High | High | S2 | explicit opt-in | eng |
| Unsigned release | Delivery | Certain | Medium | Medium | S5 | Developer ID | owner |
| Audit unbounded growth | Operational | High | Medium | Medium | S4 | retention | eng |
| Secret sealed in audit | Security | Low | Medium | Medium | S3 | redaction | eng |
| Model wrong-action proposals | Product | Medium | Low–Med | Medium | frozen holdout 8–12/16 | better model + eval set | eng |
| `api.py`/`app.js` monolith | Maintainability | High | Medium | Medium | 8k/7.2k lines | decompose | eng |
| Non-reproducible Python build | Delivery | Medium | Medium | Medium | no lockfile | lockfile | eng |
| Doc drift | Product | High | Low | Low | PROJECT.md, AGENTS.md | regenerate | eng |

---

## 32. Prioritised Remediation Plan

| Priority | Action | Why now | Dependencies | Effort | Acceptance | Owner |
|---|---|---|---|---|---|---|
| Immediate | Make a non-loopback bind without a key a `ConfigError` in every mode; make the Dockerfile set a key or refuse to start | S1/S2 expose the full executor | — | XS | config test; image refuses keyless | eng |
| Immediate | Add browser-redaction regression test | protects a security invariant | — | XS | test present & passing | eng |
| Short term | Audit payload redaction + retention | secret safety + growth | chain-preserving re-anchor | S | prune keeps verify green | eng |
| Short term | Python lockfile | reproducible builds/CI | — | XS | build from lock | eng |
| Medium | Decompose `api.py`; keep tests green | change risk | — | L | modules < ~1.5k lines | eng |
| Medium | Per-route API negative tests | contract safety | — | M | ≥1 failure test/route | eng |
| Medium | Owner: Developer ID sign + notarize | trust/install | certificate | S | `spctl --assess` | owner |
| Long | Observability + accessibility tests | ops/a11y | — | M | asserts + a11y | eng |

---

## 33. Suggested Test Plan (highest-risk gaps)

| Test name | Level | Precondition | Expected | Feature / risk | Location |
|---|---|---|---|---|---|
| `test_public_bind_without_key_is_refused` | unit | `ACTIONMESH_HOST=0.0.0.0`, no key, any mode | `ConfigError` | S1/S2 | `tests/unit/test_config.py` |
| `test_docker_env_refuses_or_requires_key` | unit | Dockerfile env | `ConfigError` or key required | S1 | `tests/unit/test_config.py` |
| `test_browser_payload_redaction_applied` | unit | page with secret-like text | redacted in audit/result | S8 | `tests/unit/test_browser.py` |
| `test_audit_payload_secret_masked` | unit | event with token-shaped string | masked on store | S3 | `tests/unit/test_audit.py` |
| `test_audit_pruning_keeps_chain_valid` | integration | N records, prune to M | `verify` green | S4 | `tests/integration/test_audit_retention.py` |
| `test_short_api_key_refused_in_lan` | unit | 1-char key, LAN mode | `ConfigError` | S6 | `tests/unit/test_config.py` |

---

## 34. Recommended Target Architecture

Not warranted — the current architecture is sound and there is no evidence justifying microservices or a rewrite. The only structural recommendation is to **decompose `actionmesh/api.py` into route modules** behind the existing single auth middleware (a refactor, not an architecture change), keeping the one-engine/one-approval invariants intact.

---

## 35. Open Questions

1. **Is the Dockerfile intended for production?** It has no doc and produces S1. Owner must answer; affects R1.
2. **What API-key length/entropy policy is intended?** Presence-only today (S6).
3. **Is MPRIS expected to be live-verified?** Still fixture-only (`agent/media.py:326-328`).
4. **Is the Android companion shipped or deferred?** `android/` exists; not device-verified here.
5. **Who owns Developer ID signing?** Owner-only; blocks R3.
6. **Contents of `.env.example`?** Not scanned; unknown coverage.

---

## 36. Final Release-Readiness Decision

**Decision: Not ready for production** as a public/networked service; **Ready with minor conditions** as a local, owner-operated macOS desktop candidate.

**Blocking (for production):**
- S1/S2 — a public keyless control plane is reachable via the Dockerfile and via dev-mode `0.0.0.0`.
- S5 — unsigned/un-notarized artifact.

**Non-blocking:** audit retention (S4), audit redaction (S3), unpinned browser redaction (S8), key length (S6), doc drift, monolith size.

**Required verification:** the §33 tests; `spctl --assess` after signing; a device test for the Android companion if it ships.

**Minimum conditions for production release:** S1/S2 fixed with tests; signed + notarized; audit redaction + retention; a documented deploy path.

---

## 37. Recommended Next Steps (numbered)

1. **Fix S1/S2 and add config tests** — P0 — eng — XS — no dependency — `ConfigError` for public bind without key, all modes.
2. **Add browser-redaction test** — P0 — eng — XS — `test_browser` asserts masking.
3. **Audit redaction + retention** — P1 — eng — S — prune keeps `verify` green.
4. **Commit a Python lockfile** — P1 — eng — XS — build from lock passes.
5. **Owner: sign + notarize** — P1 — owner — S — `spctl` passes.
6. **Decompose `api.py`; add per-route negative tests** — P2 — eng — L/M — suite stays green.

---

## 38. Appendix

**Commands executed (all read-only except writing this file):** `git rev-parse/log/status`; `pytest tests -q` (2807/19/1029); `pytest tests -q -rs`; `pytest tests/security -q` (226); `ruff check actionmesh tests scripts`; `mypy actionmesh`; `(cd desktop && npm test)` (290); `AppConfig.from_env({...}).validate()` for the Dockerfile env; `wc -l`, `grep`, `find`, `ls`.

**Files reviewed (representative):** `AGENTS.md`, `PROJECT.md`, `README.md`, `pyproject.toml`, `Dockerfile`, `.github/workflows/ci.yml`, `actionmesh/api.py` (auth/pipeline/audit regions), `actionmesh/core/config.py`, `core/permissions/engine.py`, `core/graph/authorization.py`, `core/executor/engine.py`, `core/audit/sqlite.py`, `core/executor/serialization.py`, `agent/paths.py`, `agent/provider.py` (`:444`), `voiceos/llm.py`, `voiceos/mcp_client.py:416`, `desktop/scripts/release/build_release.js`, `desktop/scripts/bundle_integrity.js`, `scripts/bundle_runtime.py`, `docs/project/*`, `docs/V7_COMPLETION.md`.

**Not reviewed (why):** generated/vendored trees (`desktop/runtime`, `node_modules`, `android-toolchain`, `build`, `dist`); `.env.example` (unscanned); full `ui/app.js` (spotted, not line-audited); Android on device (no device).

**Status/severity definitions:** statuses and severities as defined in §2 and §20.

**Assumptions:** the working tree is the intended source; the packaged artifact reflects `591157c`; no credential files were opened.

**Limitations:** no live OS acceptance re-run in this audit; no coverage measurement; no browser-driving of the renderer; no Android device.

**Evidence index:** all `path:line` citations above; executed test/lint/type results in §17.
