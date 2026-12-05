# API Reference

*Derived from `actionmesh/api.py` (8,044 lines, 135 route decorators as of
2026-12-05). No route is documented here unless it exists in source; this table
is regenerated from the decorators themselves. Auth: every route runs through
`_context()` (actor identity) and `_record_scope` (record scoping);
client-supplied `grants` are **rejected**. Loopback/event-stream principal
checks are server-side. Prose descriptions for each route live in
[`docs/rest-api.md`](../rest-api.md), which `tests/unit/test_docs_freshness.py`
keeps in sync with the registered surface in both directions.*

| Method | Path | Purpose | Source |
|---|---|---|---|
| GET | `/health` | Service and protocol status; the only route outside the API-key boundary | `api.py:2180` |
| GET | `/ready` | Readiness: mode, durable-store and audit reachability, online-device count (never gates on device connectivity) | `api.py:2184` |
| GET | `/dashboard` | The control room, also installable as a PWA | `api.py:2239` |
| GET | `/voice` | VoiceOS: the microphone surface. Transcript → `/plan` → an explicit run press → `/execute` → the existing approval gate → `/events` → `/executions/{execution_id}`. It cannot record a consent or mint a pairing, and every privileged step is its own press — `docs/voiceos.md` is the contract, `tests/unit/test_voice.py` pins it | `api.py:2243` |
| GET | `/manifest.webmanifest` | Installable-app shell assets | `api.py:2258` |
| GET | `/sw.js` | Installable-app shell assets | `api.py:2262` |
| GET | `/icon.svg` | Installable-app shell assets | `api.py:2273` |
| GET | `/metrics` | Process counters | `api.py:2281` |
| GET | `/capabilities` | Discover registered capabilities; optional `provider` filter | `api.py:2285` |
| GET | `/devices` | Registered devices, with presence derived from heartbeats (C19) | `api.py:2297` |
| GET | `/devices/{device_id}` | One device record; 404 when unknown | `api.py:2302` |
| POST | `/devices/{device_id}/revoke` | Forget a device **and** revoke the identity bound to it. A paired device may do this only to itself; any other name answers the same 404 as an unknown one | `api.py:2310` |
| POST | `/pairing/code` | Mint a pairing code for an enrolled laptop — **loopback only** | `api.py:2361` |
| POST | `/pairing/revoke` | Burn every outstanding code — **loopback only** | `api.py:2403` |
| POST | `/pair` | Spend a code: binds a phone identity and returns its token, once | `api.py:2410` |
| POST | `/agents/register` | The paired device registers **itself** into the mesh. Device identity comes from the presented credential, never from the body; advertised capabilities must exist in this deployment's registry | `api.py:2462` |
| POST | `/agents/heartbeat` | Keep the credential's own device current. A device that stops beating turns offline by the registry's staleness rule | `api.py:2561` |
| POST | `/agents/claim` | Take one authorized action queued for this device, or `{"claimed": false}`. Exactly-once: the node leaves the queue as it is handed over, so two agents cannot both run it | `api.py:2583` |
| POST | `/agents/complete` | Report what the agent did. The report is evidence, not a verdict: the record is finalised `independently_verified: false` and the action's verification strategy still decides | `api.py:2631` |
| POST | `/plan` | **Propose** candidate actions from natural-language intent (C18) | `api.py:2668` |
| POST | `/execute` | Validate and execute a graph | `api.py:2710` |
| GET | `/executions/{execution_id}` | One record. 404 for an execution that is not yours, so the answer cannot confirm which ids exist | `api.py:2734` |
| GET | `/executions` | Recent execution records — **only the caller's own**; `limit` is 1–100 | `api.py:2744` |
| GET | `/events/stream-ticket` | Exchange a device credential for a short-lived, watch-only stream ticket | `api.py:2800` |
| GET | `/events` | SSE stream; optional `execution_id`, `ticket`, resumes on `Last-Event-ID` | `api.py:2818` |
| WS | `/ws/events` | WebSocket event stream; optional `execution_id`, `ticket`, `last_event_id` | `api.py:2848` |
| GET | `/approvals` | Submit an approval decision keyed by `action_id`; with `execution_id`, resumes a waiting run. **A device may decide only its own waiting actions** — 403 otherwise, 404 for an id it has none of | `api.py:2897` |
| POST | `/approvals` | Submit an approval decision keyed by `action_id`; with `execution_id`, resumes a waiting run. **A device may decide only its own waiting actions** — 403 otherwise, 404 for an id it has none of | `api.py:2915` |
| POST | `/consents` | Record a consent **server-side** — the only way to grant a permission. A paired device may omit `actor_id` and the server takes it from the credential; naming another actor is the operator's act | `api.py:3070` |
| DELETE | `/consents/{scope}` | Withdraw a standing consent. Revoking is the safe direction, so it is not gated like granting — but the actor is still named: a device withdraws only its own, an operator says whose, and a scope two actors hold keeps the other's grant | `api.py:3104` |
| GET | `/consents` | Record a consent **server-side** — the only way to grant a permission. A paired device may omit `actor_id` and the server takes it from the credential; naming another actor is the operator's act | `api.py:3133` |
| POST | `/executions/{execution_id}/cancel` | Request cancellation of your own execution. Answers `status: "requested"`. A provider call already in flight is interrupted, and the executor awaits that call's own cleanup before it reports the run; a run that is between steps stops at the next boundary. The run's real state comes from the record or the stream | `api.py:3156` |
| GET | `/audit` | Audit chain records — **only the caller's own**; the chain verdict and head are shared | `api.py:3179` |
| GET | `/audit/verify` | Recompute the hash chain and report where it breaks | `api.py:3201` |
| POST | `/voiceos/missions` | Persistent missions, newest first. Local operator only | `api.py:3356` |
| GET | `/voiceos/mission-templates` | The typed mission templates this build ships, with the parameters each takes | `api.py:3438` |
| GET | `/voiceos/missions` | Persistent missions, newest first. Local operator only | `api.py:3446` |
| GET | `/voiceos/missions/{mission_id}` | One mission with its recovery attempts and the actions still awaiting a decision | `api.py:3457` |
| POST | `/voiceos/missions/{mission_id}/cancel` | Stop a mission for real: closes its parked actions so no approval can resume them, asks its in-flight executions to stop, then marks it cancelled. `409` if the lifecycle forbids it | `api.py:3489` |
| POST | `/voiceos/missions/{mission_id}/pause` | Stop dispatching for a mission, leaving it resumable. `409` if the lifecycle forbids it | `api.py:3545` |
| POST | `/voiceos/missions/{mission_id}/resume` | Let a paused mission act again. A cancelled mission cannot be resumed; that is `409` | `api.py:3557` |
| GET | `/voiceos/missions/{mission_id}/incidents` | The incidents a mission opened, one per failure, with the hypotheses CausalXRay could build and its conclusion | `api.py:3569` |
| GET | `/voiceos/missions/{mission_id}/receipts` | Recovery receipts binding proposal, approval, attempt, execution and the independent observations. Attempts that cannot establish a receipt are listed under `unavailable` with a reason | `api.py:3587` |
| GET | `/vantage/v1/discover` | The **actual Vantage wire contract** (distinct from the `/bridge/v1/contract` descriptor above): a response envelope `{vantage_contract, ok, service, capability, result, error}` whose `result` is `{version, capabilities:[...]}` — the actions the registry implements. Read-only; authorizes nothing. A paired credential is required off loopback (else `401`); an `X-Interop-Contract` naming an unknown major is `409` | `api.py:3705` |
| POST | `/vantage/v1/execute` | The actual Vantage execute contract: body `{action, confirmation_id, params?}`. The graph is built server-side from the **registered** definition (`vantage_compat.graph_for_action`) — the body cannot supply grants, policy or risk; risk is the registry's. Runs through `engine.execute` (the one pipeline). A risk-gated action parks and returns `ok:false` with the pending `execution_id` (approve out-of-band via `/approvals`); on success `result` is `{receipt_id, state, output}`. Actor is derived server-side from the credential, never the body | `api.py:3723` |
| GET | `/bridge/v1/contract` | G12 Vantage interoperability: the **versioned contract descriptor** an external client negotiates against. Reports `contract_version` (this build speaks `1`), `protocol_version`, `api_contract`, the registry's implemented capabilities, and the **existing** routes to propose (`/plan`), execute (`/execute`), approve (`/approvals`), poll (`/executions`) and cancel. Authorizes nothing; describes only. An unknown `contract_version` query parameter is `409`. A paired credential off loopback must arrive over https, else `403` | `api.py:3782` |
| GET | `/bridge/v1/incidents/{incident_id}` | One incident, projected from the mission store (structured fields and hypotheses; raw observation detail withheld), scoped to the caller's own mission. Another actor's incident and a missing one both answer `404`. An unknown `contract_version` is `409` | `api.py:3796` |
| GET | `/bridge/v1/missions/{mission_id}/evidence` | A mission's incidents and recovery receipts as one evidence bundle, reusing the same receipt builder and accessors as the routes above. Attempts that cannot establish a receipt are under `unavailable`; the executor never certifies itself. Scoped to the caller's own mission (`404` otherwise). An unknown `contract_version` is `409` | `api.py:3823` |
| POST | `/voiceos/skills` | Validate and store a **skill** (G10) — a versioned wrapper over an `ActionGraph` workflow. Refused (`422`) if any action type is not a registered capability, the graph is unsound, or the body carries `grants`, `permissions` or `policy`; stored **inert** (`stored`) until activated. A skill carries no authority: the declared risk can never lower `max(action, definition)`, and the policy engine still decides every action | `api.py:3885` |
| GET | `/voiceos/skills` | Validate and store a **skill** (G10) — a versioned wrapper over an `ActionGraph` workflow. Refused (`422`) if any action type is not a registered capability, the graph is unsound, or the body carries `grants`, `permissions` or `policy`; stored **inert** (`stored`) until activated. A skill carries no authority: the declared risk can never lower `max(action, definition)`, and the policy engine still decides every action | `api.py:3911` |
| GET | `/voiceos/skills/{skill_id}` | One skill version (default newest) as a manifest; `404` when unknown | `api.py:3919` |
| POST | `/voiceos/skills/{skill_id}/activate` | Activate one version (`409` if revoked). An activation is keyed to that version only | `api.py:3928` |
| POST | `/voiceos/skills/{skill_id}/disable` | Disable the newest version: it stops being runnable, reversibly | `api.py:3956` |
| POST | `/voiceos/skills/{skill_id}/revoke` | Revoke **every** version, terminally. A revoked skill cannot be activated or executed | `api.py:3966` |
| POST | `/voiceos/skills/{skill_id}/versions` | Store a new version, validated as a create is. It is inert, so an old activation/approval does not authorize its changed behaviour | `api.py:3984` |
| POST | `/voiceos/skills/{skill_id}/execute` | Run an **active** skill's workflow through the one pipeline — the same `_validated_graph` + `engine.execute` path `/execute` uses, under the caller's own consents and the standing policy. `409` if not active/current; a CRITICAL action still parks for approval | `api.py:4013` |
| POST | `/voiceos/mcp/servers` | Register a local **stdio MCP server** launch command, validated against this laptop's command boundary exactly as a terminal action is (allowlisted executable, argv list not a shell string, contained directory). Stored **disabled**; nothing is launched and no tool is exposed. `422` if the command is not permitted, `503` when no laptop agent is configured (no boundary to launch against). Local operator only | `api.py:4084` |
| GET | `/voiceos/mcp/servers` | Register a local **stdio MCP server** launch command, validated against this laptop's command boundary exactly as a terminal action is (allowlisted executable, argv list not a shell string, contained directory). Stored **disabled**; nothing is launched and no tool is exposed. `422` if the command is not permitted, `503` when no laptop agent is configured (no boundary to launch against). Local operator only | `api.py:4124` |
| GET | `/voiceos/mcp/servers/{server_id}/tools` | Discover a server's tools (opening the connection if needed). Descriptions only: each tool's `input_schema`, `fingerprint`, and whether an operator `approved` it. Discovery authorizes nothing. Local operator only | `api.py:4137` |
| POST | `/voiceos/mcp/servers/{server_id}/enable` | Launch and register an enabled server, inserting its `McpProvider` on the engine. `502` if it will not start. Local operator only | `api.py:4152` |
| POST | `/voiceos/mcp/servers/{server_id}/disable` | Stop a server and drop its provider. A later call to it is refused. Local operator only | `api.py:4175` |
| POST | `/voiceos/mcp/servers/{server_id}/tools/{tool_name}/approve` | Register one **discovered** tool as an action from the *operator's* contract — `action_name`, `risk`, concrete catalog `permissions` — never the server's. The definition then runs through the one pipeline (registry → PolicyEngine → consents → approval → executor → `McpProvider`); approval authorizes nothing. A discovered tool with no approval stays an unknown action the registry rejects. A changed tool contract leaves the old approval stale. `422` for an unknown tool, wildcard/unknown scope, or duplicate action name. Local operator only | `api.py:4193` |
| GET | `/voiceos/runtime` | What the persistent-mission runtime is doing: storage, observation, recovery, coordinator and mission counts, each reported separately | `api.py:4248` |
| POST | `/voiceos/messages` | One VoiceOS turn: intent, conversational references and a proposed task session. It never runs anything — the answer carries `ran: false` always (C34) | `api.py:4321` |
| POST | `/voiceos/arbitrate` | Resolve several specialists' claims about one question. Reports, per contested statement, whether the roles **agreed**, were in **conflict**, or asserted without evidence, with the distinct evidence behind each. Agreement counts distinct sources, so two roles citing one file are one finding. An unsupported voice rides along as dissent rather than disappearing. Returns `authorizes: false` always — it decides which finding to believe, never whether an action may run | `api.py:4401` |
| POST | `/voiceos/guide` | Which of a caller-supplied list of example phrasings this deployment's planner would actually route. A **measurement**, not a promise: each phrase runs through the same planner a real turn uses. Proposes nothing, authorizes nothing, runs nothing (C41) | `api.py:4485` |
| GET | `/voiceos/status` | Whether the next turn is answered by a model or by the deterministic planner: `mode` is `ai_model` or `deterministic`, with a `mode_label` for the UI chip and a `reason` when a configured provider could not be used. `state` is the shell's last verified connection state (empty when there is no bridge). **`configured` is not `usable`**: a provider whose key the provider rejected still reads configured and implemented, and a refusing `state` (`missing_key`, `invalid_credentials`, `rate_limited`, `timeout`, `provider_unavailable`, `malformed`) forces `mode: deterministic` with the shell's own sentence as the reason. A built provider is not a proven one — `/voiceos/messages` returns the per-turn note that says what actually happened (C41) | `api.py:4550` |
| GET | `/voiceos/conversation` | This actor's conversation context: history, active session, and the observed items a later turn may refer to | `api.py:4701` |
| GET | `/voiceos/sessions` | Recent task sessions — only the caller's own; `limit` is 1–100 | `api.py:4726` |
| GET | `/voiceos/sessions/{session_id}` | One session with its steps and what was observed. 404 for a session that is not yours | `api.py:4748` |
| POST | `/voiceos/sessions/{session_id}/run` | Advance the session one authorised step. Every step is an ordinary `/execute` under the caller's own credential, so a parked step stops here and asks | `api.py:4886` |
| POST | `/voiceos/sessions/{session_id}/diagnose` | Explain the log this session's `device.process.logs` step actually read. Redacts and bounds the excerpt before anything leaves the machine, and answers `unavailable` — with the evidence, not a guess — when no analyst is configured | `api.py:4938` |
| POST | `/voiceos/sessions/{session_id}/cancel` | Ask ActionMesh to stop the live step. Answers `requested` (or `nothing_running`); the record confirms what actually stopped | `api.py:5031` |
| GET | `/continuum` | Saved local Goal Contract and its current observation / validate and save a typed contract | `api.py:5253` |
| POST | `/continuum` | Saved local Goal Contract and its current observation / validate and save a typed contract | `api.py:5265` |
| POST | `/continuum/check` | Request one observation cycle through the existing ActionMesh orchestrator | `api.py:5291` |
| POST | `/continuum/stop-demo` | Stop only the dedicated demo runtime | `api.py:5297` |
| GET | `/api/v1/projects` | List registered local projects and the selected project (loopback operator only) | `api.py:5316` |
| POST | `/api/v1/projects` | List registered local projects and the selected project (loopback operator only) | `api.py:5322` |
| POST | `/api/v1/projects/{project_id}/select` | Select a registered project | `api.py:5358` |
| GET | `/api/v1/projects/{project_id}/services` | List registered managed services for the project | `api.py:5367` |
| POST | `/api/v1/projects/{project_id}/services/{service_id}/actions` | Request start or stop for one registered service through the existing policy, approval, execution, and verification pipeline; stopping requires a live process identity owned by the current laptop agent | `api.py:5374` |
| POST | `/api/v1/projects/{project_id}/services` | List registered managed services for the project | `api.py:5456` |
| POST | `/api/v1/projects/{project_id}/services/{service_id}/revision` | Replace a service definition as a new immutable revision, validated exactly as registration is and authorised by `device.server.define`; it never launches anything. A repair approved against an earlier revision is refused at dispatch rather than run against the new definition | `api.py:5476` |
| GET | `/api/v1/projects/{project_id}/services/{service_id}/revisions` | Read a service's definition history, newest first; each revision is immutable so a receipt or incident can cite the exact definition it acted on | `api.py:5545` |
| GET | `/api/v1/projects/{project_id}/resources` | The resource relationships this project's own registrations establish, scoped to its services; every edge carries its provenance, since a configured dependency and an inferred one are different claims | `api.py:5565` |
| GET | `/api/v1/projects/{project_id}/status` | Inspect the selected directory through the laptop action pipeline; includes the authoritative execution id and verification state | `api.py:5603` |
| GET | `/api/v1/projects/{project_id}/tasks` | List the project's registered task definitions, revisions, and enabled state | `api.py:5629` |
| GET | `/api/v1/projects/{project_id}/tasks/{task_id}` | Inspect one project-scoped task and its current immutable revision snapshot | `api.py:5645` |
| GET | `/api/v1/projects/{project_id}/tasks/{task_id}/revisions` | List immutable task revisions without changing prior run definitions | `api.py:5661` |
| POST | `/api/v1/projects/{project_id}/tasks` | List the project's registered task definitions, revisions, and enabled state | `api.py:5669` |
| PUT | `/api/v1/projects/{project_id}/tasks/{task_id}` | Inspect one project-scoped task and its current immutable revision snapshot | `api.py:5732` |
| PATCH | `/api/v1/projects/{project_id}/tasks/{task_id}/enabled` | Disable or re-enable a task using compare-and-swap revision checking; each change creates a new immutable revision | `api.py:5809` |
| DELETE | `/api/v1/projects/{project_id}/tasks/{task_id}` | Inspect one project-scoped task and its current immutable revision snapshot | `api.py:5825` |
| POST | `/api/v1/projects/{project_id}/tasks/{task_id}/run` | Revalidate project, working directory, current executable policy, and enabled state, then request execution through the existing ActionMesh policy and approval pipeline | `api.py:5840` |
| POST | `/voiceos/project-command` | Resolve a deterministic registered build/test/lint/type-check command against the persisted active project. Preview first; confirmation must include task ID, immutable revision, and idempotency key, then execution uses the normal ActionMesh policy and approval route | `api.py:5902` |
| GET | `/voiceos/project-workflows/{workflow_id}` | Read durable workflow state and append-only state events, reconciling linked task execution against the authoritative execution record | `api.py:5990` |
| GET | `/api/v1/projects/{project_id}/workflows` | Page durable project workflow history by creation time | `api.py:6020` |
| GET | `/api/v1/projects/{project_id}/task-runs` | Paginated task-run metadata reconciled from authoritative execution records; output content is excluded | `api.py:6032` |
| GET | `/api/v1/projects/{project_id}/task-runs/{run_id}/output` | Read actor-scoped, bounded transient stdout/stderr while retained by the backend; the desktop main process may cache the explicitly requested, redacted output encrypted in the active profile when OS encryption is available | `api.py:6102` |
| POST | `/api/v1/projects/{project_id}/task-runs/{run_id}/verify` | Independently verify expected exit, optional artifact/hash, and optional same-project registered-service HTTP health; returns a verdict plus a new immutable provenance-linked evidence record | `api.py:6153` |
| GET | `/api/v1/projects/{project_id}/task-runs/{run_id}/evidence` | List actor-scoped, append-only ProofLens records for one task run; supports `limit`, `offset`, `verdict`, `observer_type`, `since`, and `until` filters and returns bounded condition state, freshness, provenance, digests, and execution references without raw task output | `api.py:6293` |
| POST | `/api/v1/projects/{project_id}/files/hash` | Capture one bounded, project-relative SHA-256 baseline through the existing `file.read` policy and verification pipeline; response contains digest metadata, never file contents | `api.py:6321` |
| POST | `/api/v1/projects/{project_id}/open` | Open a registered project with a supported editor through policy and approval | `api.py:6363` |
| POST | `/api/v1/projects/{project_id}/archive` | Archive a project registration; goal and execution history remains stored | `api.py:6387` |
| GET | `/api/v1/goals` | List active Goal Contracts, optionally filtered by `project_id`; supports pagination | `api.py:6400` |
| POST | `/api/v1/goals` | List active Goal Contracts, optionally filtered by `project_id`; supports pagination | `api.py:6428` |
| GET | `/api/v1/goals/{goal_id}` | Read one Goal Contract and its latest stored observation | `api.py:6545` |
| PATCH | `/api/v1/goals/{goal_id}` | Read one Goal Contract and its latest stored observation | `api.py:6553` |
| POST | `/api/v1/goals/{goal_id}/observe` | Request a fresh observation through the existing ActionMesh pipeline | `api.py:6644` |
| GET | `/api/v1/goals/{goal_id}/recoveries` | Review durable recovery attempts and reconcile linked execution outcomes | `api.py:6681` |
| POST | `/api/v1/goals/{goal_id}/recover` | For a violated HTTP service goal with manual recovery enabled, submit one registered-service restart through ActionMesh policy and approval | `api.py:6689` |
| POST | `/api/v1/goals/{goal_id}/monitor` | Enable or disable recurring observation for a goal; observation does not authorize recovery | `api.py:6885` |
| POST | `/api/v1/goals/{goal_id}/pause` | Pause a Goal Contract and its recurring observations | `api.py:6926` |
| POST | `/api/v1/goals/{goal_id}/resume` | Resume a paused Goal Contract | `api.py:6934` |
| POST | `/api/v1/goals/{goal_id}/archive` | Archive a Goal Contract without deleting its history | `api.py:6942` |
| GET | `/api/v1/goals/{goal_id}/events` | List durable goal events with pagination and linked execution ids | `api.py:6950` |
| GET | `/api/v1/events` | List durable project and goal events, optionally filtered by project, with pagination | `api.py:6965` |
| GET | `/api/v1/goals/{goal_id}/evidence` | List persisted observation evidence with pagination | `api.py:6981` |
| POST | `/parallelworld/previews` | Validate a typed file-operation plan and evaluate it; list available preview summaries | `api.py:7102` |
| GET | `/parallelworld/previews` | Validate a typed file-operation plan and evaluate it; list available preview summaries | `api.py:7160` |
| GET | `/parallelworld/previews/{preview_id}` | Preview metadata and the settled/planned operations | `api.py:7186` |
| POST | `/parallelworld/previews/{preview_id}/apply` | Check the expected source state and apply the preview through the existing pipeline | `api.py:7358` |
| POST | `/parallelworld/compensations` | Undo one settled operation from a preview | `api.py:7464` |
| POST | `/parallelworld/compensations/{preview_id}/verify` | Re-read the world and confirm the compensation | `api.py:7617` |
| POST | `/automations/draft` | Read a sentence into a **draft** for review (C39). Nothing is stored and nothing runs: `created` is always `false`, the steps can only come from an operator template, and an unmatched sentence gets a trigger plus the reason it has no steps | `api.py:7786` |
| GET | `/automations` | The library — **only the caller's own**, with the local ticker's status and a note when automations are in memory only and will not survive a restart | `api.py:7811` |
| GET | `/automations/status` | Whether the in-process ticker is alive, its grace window, and the closed list of event types that can trigger a run | `api.py:7830` |
| GET | `/automations/runs` | Automation history — scheduled, event and manual runs, including `missed` occurrences that were recorded rather than run late. Optional `workflow_id` | `api.py:7839` |
| POST | `/automations` | The library — **only the caller's own**, with the local ticker's status and a note when automations are in memory only and will not survive a restart | `api.py:7854` |
| GET | `/automations/{workflow_id}` | One automation. 404 for one that is not yours | `api.py:7881` |
| PUT | `/automations/{workflow_id}` | One automation. 404 for one that is not yours | `api.py:7886` |
| POST | `/automations/{workflow_id}/enabled` | Arm or disarm. Disabling stops future occurrences; it does not kill a run already in progress | `api.py:7921` |
| POST | `/automations/{workflow_id}/run` | Press run: one fresh session under the **caller's own** credential, so every step goes through consent, risk and the approval gate again. A previous approval does not carry over | `api.py:7972` |
| DELETE | `/automations/{workflow_id}` | One automation. 404 for one that is not yours | `api.py:8028` |

## Error semantics

- Validation failures (unknown action, unknown parameter, client-supplied
  grants) → 4xx, fail-closed, audited.
- `DENY` decisions → the execution is denied and recorded; nothing runs.
- `ASK` decisions → the node parks in `awaiting_approval()` until
  `POST /approvals` names its `action_id`.
- Provider failures → `ProviderError` → node `failed`, result carries the
  failure kind; compensation may follow.
- Unverified/`REQUIRES_USER` → reported as such, never as success.

## SSE / event formats

- `GET /events/stream-ticket` → `{ticket}` (actor-scoped, expiring).
- `GET /events?ticket=…` → `text/event-stream` of `MeshEvent` JSON:
  `{execution_id, type, payload, timestamp}`. Non-transient events are
  persisted (`mesh_events` table); transient events (live process
  output) reach only subscribers and a bounded in-memory buffer
  (`core/events.py`: `MAX_TRANSIENT_EXECUTIONS`), never the audit chain.

## Related tests

`tests/unit/test_api.py`, `test_device_api.py`, `test_pairing_api.py`,
`test_audit_api.py`, `test_security_api.py`, `test_voiceos.py`,
`test_automations.py`, `test_docs_freshness.py`.
