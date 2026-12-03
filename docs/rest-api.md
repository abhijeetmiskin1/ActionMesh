# REST API

The initial C8 transport is exposed by `actionmesh.api:create_app`.
`app = create_app()` provides the default seeded registry, policy engine, and
simulated providers. Deployments and tests may inject an `ExecutionEngine`.

## Endpoints

| Method | Path | Purpose |
| --- | --- | --- |
| GET | `/health` | Service and protocol status; the only route outside the API-key boundary |
| GET | `/ready` | Readiness: mode, durable-store and audit reachability, online-device count (never gates on device connectivity) |
| GET | `/dashboard` | The control room, also installable as a PWA |
| GET | `/voice` | VoiceOS: the microphone surface. Transcript → `/plan` → an explicit run press → `/execute` → the existing approval gate → `/events` → `/executions/{execution_id}`. It cannot record a consent or mint a pairing, and every privileged step is its own press — `docs/voiceos.md` is the contract, `tests/unit/test_voice.py` pins it |
| GET | `/manifest.webmanifest`, `/sw.js`, `/icon.svg` | Installable-app shell assets |
| POST | `/plan` | **Propose** candidate actions from natural-language intent (C18) |
| POST | `/voiceos/messages` | One VoiceOS turn: intent, conversational references and a proposed task session. It never runs anything — the answer carries `ran: false` always (C34) |
| POST | `/voiceos/guide` | Which of a caller-supplied list of example phrasings this deployment's planner would actually route. A **measurement**, not a promise: each phrase runs through the same planner a real turn uses. Proposes nothing, authorizes nothing, runs nothing (C41) |
| POST | `/voiceos/arbitrate` | Resolve several specialists' claims about one question. Reports, per contested statement, whether the roles **agreed**, were in **conflict**, or asserted without evidence, with the distinct evidence behind each. Agreement counts distinct sources, so two roles citing one file are one finding. An unsupported voice rides along as dissent rather than disappearing. Returns `authorizes: false` always — it decides which finding to believe, never whether an action may run |
| GET | `/voiceos/conversation` | This actor's conversation context: history, active session, and the observed items a later turn may refer to |
| GET | `/voiceos/status` | Whether the next turn is answered by a model or by the deterministic planner: `mode` is `ai_model` or `deterministic`, with a `mode_label` for the UI chip and a `reason` when a configured provider could not be used. `state` is the shell's last verified connection state (empty when there is no bridge). **`configured` is not `usable`**: a provider whose key the provider rejected still reads configured and implemented, and a refusing `state` (`missing_key`, `invalid_credentials`, `rate_limited`, `timeout`, `provider_unavailable`, `malformed`) forces `mode: deterministic` with the shell's own sentence as the reason. A built provider is not a proven one — `/voiceos/messages` returns the per-turn note that says what actually happened (C41) |
| GET | `/voiceos/sessions` | Recent task sessions — only the caller's own; `limit` is 1–100 |
| GET | `/voiceos/sessions/{session_id}` | One session with its steps and what was observed. 404 for a session that is not yours |
| POST | `/voiceos/sessions/{session_id}/run` | Advance the session one authorised step. Every step is an ordinary `/execute` under the caller's own credential, so a parked step stops here and asks |
| POST | `/voiceos/sessions/{session_id}/cancel` | Ask ActionMesh to stop the live step. Answers `requested` (or `nothing_running`); the record confirms what actually stopped |
| GET | `/voiceos/runtime` | What the persistent-mission runtime is doing: storage, observation, recovery, coordinator and mission counts, each reported separately |
| GET | `/voiceos/missions` | Persistent missions, newest first. Local operator only |
| POST | `/voiceos/missions` | Create a mission, optionally from a typed template. Carries no authority: a body with grants or permissions is `403`; `recovery` is the ceiling and an unknown policy is `422` |
| GET | `/voiceos/mission-templates` | The typed mission templates this build ships, with the parameters each takes |
| GET | `/voiceos/missions/{mission_id}` | One mission with its recovery attempts and the actions still awaiting a decision |
| POST | `/voiceos/missions/{mission_id}/cancel` | Stop a mission for real: closes its parked actions so no approval can resume them, asks its in-flight executions to stop, then marks it cancelled. `409` if the lifecycle forbids it |
| POST | `/voiceos/missions/{mission_id}/pause` | Stop dispatching for a mission, leaving it resumable. `409` if the lifecycle forbids it |
| POST | `/voiceos/missions/{mission_id}/resume` | Let a paused mission act again. A cancelled mission cannot be resumed; that is `409` |
| GET | `/voiceos/missions/{mission_id}/receipts` | Recovery receipts binding proposal, approval, attempt, execution and the independent observations. Attempts that cannot establish a receipt are listed under `unavailable` with a reason |
| GET | `/voiceos/missions/{mission_id}/incidents` | The incidents a mission opened, one per failure, with the hypotheses CausalXRay could build and its conclusion |
| GET | `/bridge/v1/contract` | G12 Vantage interoperability: the **versioned contract descriptor** an external client negotiates against. Reports `contract_version` (this build speaks `1`), `protocol_version`, `api_contract`, the registry's implemented capabilities, and the **existing** routes to propose (`/plan`), execute (`/execute`), approve (`/approvals`), poll (`/executions`) and cancel. Authorizes nothing; describes only. An unknown `contract_version` query parameter is `409`. A paired credential off loopback must arrive over https, else `403` |
| GET | `/bridge/v1/incidents/{incident_id}` | One incident, projected from the mission store (structured fields and hypotheses; raw observation detail withheld), scoped to the caller's own mission. Another actor's incident and a missing one both answer `404`. An unknown `contract_version` is `409` |
| GET | `/bridge/v1/missions/{mission_id}/evidence` | A mission's incidents and recovery receipts as one evidence bundle, reusing the same receipt builder and accessors as the routes above. Attempts that cannot establish a receipt are under `unavailable`; the executor never certifies itself. Scoped to the caller's own mission (`404` otherwise). An unknown `contract_version` is `409` |
| GET | `/vantage/v1/discover` | The **actual Vantage wire contract** (distinct from the `/bridge/v1/contract` descriptor above): a response envelope `{vantage_contract, ok, service, capability, result, error}` whose `result` is `{version, capabilities:[...]}` — the actions the registry implements. Read-only; authorizes nothing. A paired credential is required off loopback (else `401`); an `X-Interop-Contract` naming an unknown major is `409` |
| POST | `/vantage/v1/execute` | The actual Vantage execute contract: body `{action, confirmation_id, params?}`. The graph is built server-side from the **registered** definition (`vantage_compat.graph_for_action`) — the body cannot supply grants, policy or risk; risk is the registry's. Runs through `engine.execute` (the one pipeline). A risk-gated action parks and returns `ok:false` with the pending `execution_id` (approve out-of-band via `/approvals`); on success `result` is `{receipt_id, state, output}`. Actor is derived server-side from the credential, never the body |
| POST | `/voiceos/skills` | Validate and store a **skill** (G10) — a versioned wrapper over an `ActionGraph` workflow. Refused (`422`) if any action type is not a registered capability, the graph is unsound, or the body carries `grants`, `permissions` or `policy`; stored **inert** (`stored`) until activated. A skill carries no authority: the declared risk can never lower `max(action, definition)`, and the policy engine still decides every action |
| GET | `/voiceos/skills` | Each skill's newest version as a manifest, with the authoritative `effective_risk` beside the author's `declared_risk`. Local operator only |
| GET | `/voiceos/skills/{skill_id}` | One skill version (default newest) as a manifest; `404` when unknown |
| POST | `/voiceos/skills/{skill_id}/activate` | Activate one version (`409` if revoked). An activation is keyed to that version only |
| POST | `/voiceos/skills/{skill_id}/disable` | Disable the newest version: it stops being runnable, reversibly |
| POST | `/voiceos/skills/{skill_id}/revoke` | Revoke **every** version, terminally. A revoked skill cannot be activated or executed |
| POST | `/voiceos/skills/{skill_id}/versions` | Store a new version, validated as a create is. It is inert, so an old activation/approval does not authorize its changed behaviour |
| POST | `/voiceos/skills/{skill_id}/execute` | Run an **active** skill's workflow through the one pipeline — the same `_validated_graph` + `engine.execute` path `/execute` uses, under the caller's own consents and the standing policy. `409` if not active/current; a CRITICAL action still parks for approval |
| POST | `/voiceos/mcp/servers` | Register a local **stdio MCP server** launch command, validated against this laptop's command boundary exactly as a terminal action is (allowlisted executable, argv list not a shell string, contained directory). Stored **disabled**; nothing is launched and no tool is exposed. `422` if the command is not permitted, `503` when no laptop agent is configured (no boundary to launch against). Local operator only |
| GET | `/voiceos/mcp/servers` | Every registered MCP server with its live health: `enabled`, `connected`, `server_info`, `tool_count`, its `approvals`, and any `stale_approvals` whose tool contract changed. Local operator only |
| GET | `/voiceos/mcp/servers/{server_id}/tools` | Discover a server's tools (opening the connection if needed). Descriptions only: each tool's `input_schema`, `fingerprint`, and whether an operator `approved` it. Discovery authorizes nothing. Local operator only |
| POST | `/voiceos/mcp/servers/{server_id}/enable` | Launch and register an enabled server, inserting its `McpProvider` on the engine. `502` if it will not start. Local operator only |
| POST | `/voiceos/mcp/servers/{server_id}/disable` | Stop a server and drop its provider. A later call to it is refused. Local operator only |
| POST | `/voiceos/mcp/servers/{server_id}/tools/{tool_name}/approve` | Register one **discovered** tool as an action from the *operator's* contract — `action_name`, `risk`, concrete catalog `permissions` — never the server's. The definition then runs through the one pipeline (registry → PolicyEngine → consents → approval → executor → `McpProvider`); approval authorizes nothing. A discovered tool with no approval stays an unknown action the registry rejects. A changed tool contract leaves the old approval stale. `422` for an unknown tool, wildcard/unknown scope, or duplicate action name. Local operator only |
| POST | `/voiceos/sessions/{session_id}/diagnose` | Explain the log this session's `device.process.logs` step actually read. Redacts and bounds the excerpt before anything leaves the machine, and answers `unavailable` — with the evidence, not a guess — when no analyst is configured |
| POST | `/automations/draft` | Read a sentence into a **draft** for review (C39). Nothing is stored and nothing runs: `created` is always `false`, the steps can only come from an operator template, and an unmatched sentence gets a trigger plus the reason it has no steps |
| GET | `/automations` | The library — **only the caller's own**, with the local ticker's status and a note when automations are in memory only and will not survive a restart |
| POST | `/automations` | Save a plan. It grants nothing and starts nothing; a body carrying `grants` or `permissions` is refused. Every step is authorised again when it runs |
| GET | `/automations/{workflow_id}` | One automation. 404 for one that is not yours |
| PUT | `/automations/{workflow_id}` | Replace a plan, validated exactly as a create is. The stored owner is kept; an edit cannot transfer it or rewrite the last run's outcome |
| DELETE | `/automations/{workflow_id}` | Remove a plan. Run history is kept — it is a record of what happened, not a child of the plan |
| POST | `/automations/{workflow_id}/enabled` | Arm or disarm. Disabling stops future occurrences; it does not kill a run already in progress |
| POST | `/automations/{workflow_id}/run` | Press run: one fresh session under the **caller's own** credential, so every step goes through consent, risk and the approval gate again. A previous approval does not carry over |
| GET | `/automations/status` | Whether the in-process ticker is alive, its grace window, and the closed list of event types that can trigger a run |
| GET | `/automations/runs` | Automation history — scheduled, event and manual runs, including `missed` occurrences that were recorded rather than run late. Optional `workflow_id` |
| POST | `/execute` | Validate and execute a graph |
| GET | `/executions` | Recent execution records — **only the caller's own**; `limit` is 1–100 |
| GET | `/executions/{execution_id}` | One record. 404 for an execution that is not yours, so the answer cannot confirm which ids exist |
| POST | `/executions/{execution_id}/cancel` | Request cancellation of your own execution. Answers `status: "requested"`. A provider call already in flight is interrupted, and the executor awaits that call's own cleanup before it reports the run; a run that is between steps stops at the next boundary. The run's real state comes from the record or the stream |
| POST | `/approvals` | Submit an approval decision keyed by `action_id`; with `execution_id`, resumes a waiting run. **A device may decide only its own waiting actions** — 403 otherwise, 404 for an id it has none of |
| GET | `/approvals` | Executions stopped for a human, with the action ids they await (C19) — **only the caller's own**, because an approval entry carries the action's parameters |
| POST | `/consents` | Record a consent **server-side** — the only way to grant a permission. A paired device may omit `actor_id` and the server takes it from the credential; naming another actor is the operator's act |
| GET | `/consents` | List consents. A device omits `actor_id` (or repeats its own); the operator must name the actor it means |
| DELETE | `/consents/{scope}` | Withdraw a standing consent. Revoking is the safe direction, so it is not gated like granting — but the actor is still named: a device withdraws only its own, an operator says whose, and a scope two actors hold keeps the other's grant |
| GET | `/capabilities` | Discover registered capabilities; optional `provider` filter |
| GET | `/devices` | Registered devices, with presence derived from heartbeats (C19) |
| GET | `/devices/{device_id}` | One device record; 404 when unknown |
| POST | `/devices/{device_id}/revoke` | Forget a device **and** revoke the identity bound to it. A paired device may do this only to itself; any other name answers the same 404 as an unknown one |
| POST | `/pairing/code` | Mint a pairing code for an enrolled laptop — **loopback only** |
| POST | `/pairing/revoke` | Burn every outstanding code — **loopback only** |
| POST | `/pair` | Spend a code: binds a phone identity and returns its token, once |
| POST | `/agents/register` | The paired device registers **itself** into the mesh. Device identity comes from the presented credential, never from the body; advertised capabilities must exist in this deployment's registry |
| POST | `/agents/heartbeat` | Keep the credential's own device current. A device that stops beating turns offline by the registry's staleness rule |
| POST | `/agents/claim` | Take one authorized action queued for this device, or `{"claimed": false}`. Exactly-once: the node leaves the queue as it is handed over, so two agents cannot both run it |
| POST | `/agents/complete` | Report what the agent did. The report is evidence, not a verdict: the record is finalised `independently_verified: false` and the action's verification strategy still decides |
| GET | `/metrics` | Process counters |
| GET | `/audit` | Audit chain records — **only the caller's own**; the chain verdict and head are shared |
| GET | `/audit/verify` | Recompute the hash chain and report where it breaks |
| GET | `/events` | SSE stream; optional `execution_id`, `ticket`, resumes on `Last-Event-ID` |
| WS | `/ws/events` | WebSocket event stream; optional `execution_id`, `ticket`, `last_event_id` |
| GET | `/events/stream-ticket` | Exchange a device credential for a short-lived, watch-only stream ticket |
| GET | `/api/v1/projects` | List registered local projects and the selected project (loopback operator only) |
| POST | `/api/v1/projects` | Register an existing directory under the configured workspace; discovers supported project metadata without modifying files |
| POST | `/api/v1/projects/{project_id}/select` | Select a registered project |
| GET | `/api/v1/projects/{project_id}/services` | List registered managed services for the project |
| POST | `/api/v1/projects/{project_id}/services` | Register a typed command, project-confined working directory, loopback port, and HTTP health path |
| POST | `/api/v1/projects/{project_id}/services/{service_id}/actions` | Request start or stop for one registered service through the existing policy, approval, execution, and verification pipeline; stopping requires a live process identity owned by the current laptop agent |
| POST | `/api/v1/projects/{project_id}/services/{service_id}/revision` | Replace a service definition as a new immutable revision, validated exactly as registration is and authorised by `device.server.define`; it never launches anything. A repair approved against an earlier revision is refused at dispatch rather than run against the new definition |
| GET | `/api/v1/projects/{project_id}/services/{service_id}/revisions` | Read a service's definition history, newest first; each revision is immutable so a receipt or incident can cite the exact definition it acted on |
| GET | `/api/v1/projects/{project_id}/resources` | The resource relationships this project's own registrations establish, scoped to its services; every edge carries its provenance, since a configured dependency and an inferred one are different claims |
| GET | `/api/v1/projects/{project_id}/status` | Inspect the selected directory through the laptop action pipeline; includes the authoritative execution id and verification state |
| GET | `/api/v1/projects/{project_id}/tasks` | List the project's registered task definitions, revisions, and enabled state |
| GET | `/api/v1/projects/{project_id}/tasks/{task_id}` | Inspect one project-scoped task and its current immutable revision snapshot |
| GET | `/api/v1/projects/{project_id}/tasks/{task_id}/revisions` | List immutable task revisions without changing prior run definitions |
| POST | `/api/v1/projects/{project_id}/tasks` | Register a structured executable/argument task with project-relative working directory, bounded timeout/output, expected exit code, and optional artifact/SHA-256 verification |
| PUT | `/api/v1/projects/{project_id}/tasks/{task_id}` | Edit a task using its current `revision`; stale revisions return 409, and submitted runs retain their captured immutable revision |
| PATCH | `/api/v1/projects/{project_id}/tasks/{task_id}/enabled` | Disable or re-enable a task using compare-and-swap revision checking; each change creates a new immutable revision |
| DELETE | `/api/v1/projects/{project_id}/tasks/{task_id}` | Disable the project task and increment its revision; historical runs remain available |
| POST | `/api/v1/projects/{project_id}/tasks/{task_id}/run` | Revalidate project, working directory, current executable policy, and enabled state, then request execution through the existing ActionMesh policy and approval pipeline |
| GET | `/api/v1/projects/{project_id}/task-runs` | Paginated task-run metadata reconciled from authoritative execution records; output content is excluded |
| GET | `/api/v1/projects/{project_id}/task-runs/{run_id}/output` | Read actor-scoped, bounded transient stdout/stderr while retained by the backend; the desktop main process may cache the explicitly requested, redacted output encrypted in the active profile when OS encryption is available |
| POST | `/api/v1/projects/{project_id}/task-runs/{run_id}/verify` | Independently verify expected exit, optional artifact/hash, and optional same-project registered-service HTTP health; returns a verdict plus a new immutable provenance-linked evidence record |
| GET | `/api/v1/projects/{project_id}/task-runs/{run_id}/evidence` | List actor-scoped, append-only ProofLens records for one task run; supports `limit`, `offset`, `verdict`, `observer_type`, `since`, and `until` filters and returns bounded condition state, freshness, provenance, digests, and execution references without raw task output |
| POST | `/voiceos/project-command` | Resolve a deterministic registered build/test/lint/type-check command against the persisted active project. Preview first; confirmation must include task ID, immutable revision, and idempotency key, then execution uses the normal ActionMesh policy and approval route |
| GET | `/voiceos/project-workflows/{workflow_id}` | Read durable workflow state and append-only state events, reconciling linked task execution against the authoritative execution record |
| GET | `/api/v1/projects/{project_id}/workflows` | Page durable project workflow history by creation time |
| POST | `/api/v1/projects/{project_id}/files/hash` | Capture one bounded, project-relative SHA-256 baseline through the existing `file.read` policy and verification pipeline; response contains digest metadata, never file contents |
| POST | `/api/v1/projects/{project_id}/open` | Open a registered project with a supported editor through policy and approval |
| POST | `/api/v1/projects/{project_id}/archive` | Archive a project registration; goal and execution history remains stored |
| GET | `/api/v1/goals` | List active Goal Contracts, optionally filtered by `project_id`; supports pagination |
| POST | `/api/v1/goals` | Create a persistent Goal Contract for file existence, captured SHA-256 integrity, managed-process lifecycle, app, Git, or registered local HTTP service observation; SHA-256 goals require the matching `baseline_execution_id` returned by the hash endpoint |
| GET | `/api/v1/goals/{goal_id}` | Read one Goal Contract and its latest stored observation |
| PATCH | `/api/v1/goals/{goal_id}` | Update a Goal Contract's description, resource, expected value, interval, or monitoring flag |
| POST | `/api/v1/goals/{goal_id}/observe` | Request a fresh observation through the existing ActionMesh pipeline |
| POST | `/api/v1/goals/{goal_id}/pause` | Pause a Goal Contract and its recurring observations |
| POST | `/api/v1/goals/{goal_id}/resume` | Resume a paused Goal Contract |
| POST | `/api/v1/goals/{goal_id}/archive` | Archive a Goal Contract without deleting its history |
| POST | `/api/v1/goals/{goal_id}/monitor` | Enable or disable recurring observation for a goal; observation does not authorize recovery |
| POST | `/api/v1/goals/{goal_id}/recover` | For a violated HTTP service goal with manual recovery enabled, submit one registered-service restart through ActionMesh policy and approval |
| GET | `/api/v1/goals/{goal_id}/recoveries` | Review durable recovery attempts and reconcile linked execution outcomes |
| GET | `/api/v1/goals/{goal_id}/evidence` | List persisted observation evidence with pagination |
| GET | `/api/v1/goals/{goal_id}/events` | List durable goal events with pagination and linked execution ids |
| GET | `/api/v1/events` | List durable project and goal events, optionally filtered by project, with pagination |

### Managed local HTTP service goals

Service registration stores a name, command/arguments, working directory relative to the
configured workspace, port, health path, and expected HTTP status. The executable must
pass the laptop's configured command policy, and the working directory must resolve
inside the registered project. The observer connects only to `127.0.0.1`, ignores the
response body, and does not follow redirects. A service must be running under the
ActionMesh managed-process registry before it can be reported as observed; an unrelated
process occupying a port is not accepted as proof.

To create this goal type, `resource` is the registered `service_id`. Recovery is
disabled by default. Opt-in uses `{"recovery":{"enabled":true},"attempt_budget":2}`;
it creates a manual restart proposal only after a fresh violated observation. The
restart uses `device.server.start`, so the existing permission policy and exact-action
approval flow remain authoritative. Observation never starts a service. A pending or
uncertain attempt is not replayed automatically; inspect its recovery record and linked
execution first.

### Managed-process lifecycle and file-integrity goals

`managed_process` goals reference a managed service registration but observe only its
ActionMesh-owned process record. Expected conditions are `running`, `stopped`,
`exited_successfully`, `failed`, or `uncertain`. A missing process record is UNKNOWN;
the monitor does not infer ownership or stop an unrelated PID.

For `file_sha256`, first POST `{"path":"relative/file"}` to the project's `files/hash`
route. This is an explicit baseline capture under the existing `file.read` consent.
Create the goal with the returned digest as `expected` and the returned
`execution_id` as `baseline_execution_id`. The API validates that the execution really
hashed that project file before saving the contract. Files above 16 MiB, non-regular
files, symlink escapes, and files that change while being hashed do not produce a
baseline or a VERIFIED observation.

## `POST /plan` — proposing, not deciding

The only route that accepts model-shaped input. It returns a **proposal**:

```json
{
  "intent": "tell mom I'll be late then pay alice 20",
  "actions": [
    {"type": "message.send", "parameters": {"to": "mom", "message": "I'll be late"}},
    {"type": "payment.prepare", "parameters": {"recipient": "alice", "amount": 20.0}}
  ],
  "notes": []
}
```

Each action carries **only** `type` and `parameters`; a proposal has no field for
risk, permissions, dependencies or lifecycle state. Anything the planner could not
map is reported in `notes` rather than silently dropped, and an empty or
non-string intent is a 400. **Calling this route runs nothing.**

`parameters` is checked against the resolved action's own `input_schema`, and the
check is fail-closed: a required field that is missing, a value of the wrong type,
and a parameter the action **does not declare** are all rejected. The last one is
deliberate. A capability that declares `{"to", "message"}` must not accept
`{"to", "message", "command": {...}}` — the extra value would still be bound into
the call when the action dispatches. A caller that wants to pass more must register
an action that declares it.

`POST /execute` expects a JSON object containing `graph`. The optional `actor`,
`policy`, and `allow_high_risk` fields become a typed policy context. Permission
grants are never accepted from this request: call `POST /consents` first so the
server-side `ConsentStore` can record them. The graph and every embedded action
are validated at the API boundary; caller-supplied lifecycle state and action
identity are not trusted.

Example policy context (note: there is deliberately **no** `grants` key — see
`POST /consents`):

```json
{
  "actor": {"id": "user-1"},
  "policy": {
    "rules": [{"action": "message.send", "decision": "allow"}]
  }
}
```

Consent example:

```json
{
  "actor_id": "user-1",
  "scope": "message.send",
  "max_risk": "high",
  "reason": "approved messaging workflow"
}
```

Unknown actions, malformed graphs, invalid enums, injected grants, and invalid
request shapes are rejected with HTTP 400. Missing or insufficient authorization
is represented by the executor's normal denied result, not by bypassing the
authorization core.

## Two gates, both required

A consent is necessary but **not** sufficient. `PolicyEngine` matches active
grants first, then selects a rule, then falls back to `policy.default_decision`,
which is **DENY** when nothing matches. A request that omits `policy` is therefore
denied even when a valid server-side consent exists.

That is measured, not theoretical: an earlier revision of the dashboard planned
and then executed with no policy, and every plan came back `denied`. The correct
shape is a policy rule for the action **plus** a recorded consent.

The browser may declare what the workspace is willing to consider. It may never
hand the server a permission — grants come from `POST /consents` only, and
CRITICAL risk forces an approval regardless of both gates.

## Devices (C19)

A device record carries the metadata a control plane needs to name a machine —
`device_id`, `name`, `kind`, `platform`, `os_version`, `agent_version`,
`capabilities`, `online`, `last_seen` — and **no address**. There is no `host` or
`ip` field because an address is not an identity: it changes per network and two
laptops on one Wi-Fi look identical.

`kind` is one of `phone`, `laptop`, `server`, or `unknown`. `unknown` is the
fail-closed default, and a device that has not declared a role cannot be enrolled
at all. `online` in a response is **derived from the last heartbeat**, never the
flag the device asserted, so a record left claiming `online = true` after the
machine went away reads as offline.

The listing also omits `identity_id`. That handle is how the server attributes an
action; a client names a device by `device_id`.

**There is no registration route and no heartbeat route, and that is the
security property.** A device announces itself through the local agent, and a
phone is admitted only by pairing. Were a client able to register a device over
HTTP — no such route exists — the first unauthenticated step of using the port
would be minting the principal every later audit record trusts. Revocation is the
one HTTP mutation the device surface exposes, because cutting a stolen phone off
has to be reachable from the machine it controlled.

## Capabilities the agent registers (C19)

With `ACTIONMESH_AGENT=1`, `GET /capabilities` also lists `device.*` actions — but
**only the ones the configuration opened**. A capability whose boundary is closed is
not registered at all, so it fails at the registry as an unknown action rather than
reaching a policy decision, an approval prompt, or a device. That is the strongest
place to fail, and it is why `ACTIONMESH_WORKSPACE_ROOT` and
`ACTIONMESH_ALLOW_SHELL` gate capability *existence*, not merely execution.

Two reporting rules the device actions follow, because a control plane that breaks
them is just a remote desktop with extra steps:

* `device.server.status` re-probes the declared port on every call. A server that died
  after starting is reported as stopped, not replayed as the launch that succeeded.
* A refused start refuses **before** the child exists. A spawn rejected after it ran
  would leave a process holding a port with nothing that can name it — and the only
  way to stop it would be to guess its pid.

## Pairing (C19c)

Reaching port 8000 is not admission. A pairing code is the ceremony that admits a
phone: the **laptop produces it, the phone spends it**.

```json
POST /pair            {"code": "742-381", "device_id": "phone-1", "actor_id": "abhi"}
```

The response carries the device token **once** — there is no route that reads a
credential back — alongside the identity, actor, and expiry it was bound to:

```json
{
  "device_id": "phone-1",
  "actor_id": "abhi",
  "credential_id": "cred_…",
  "token": "…",
  "max_risk": "medium",
  "expires_at": "2026-11-06T12:00:00+00:00"
}
```

Minting a code is restricted to a request that arrived over loopback, because a code
is the thing a human reads off the laptop's screen; a caller on the other side of the
room who can mint one has removed the human from a ceremony whose whole job is to
include one. `ACTIONMESH_ALLOW_REMOTE_PAIRING` widens it deliberately, for a laptop
reachable only through a relay you control. Spending a code is never loopback-restricted —
that would defeat the point.

Six digits is barely 20 bits, so the length is not the protection. A code lives five
minutes, is single-use, is one-at-a-time per laptop, and every redemption attempt —
including malformed ones — counts against a window of 20 per minute. Exceed it and
every live code is revoked and pairing locks for five minutes; **minting is locked
too**, so the recovery path is to wait and ask again, and the honest cost of that is
five minutes of inconvenience against an unbounded guessing budget. The bound an
attacker gets is roughly 100 guesses per 10⁶-code space (**about 1 in 10,000**) before
the lockout trips. There is deliberately **no per-code attempt counter**: codes are
stored as keyed digests, so a wrong guess cannot be attributed to the code it was
aimed at. A limit that cannot be enforced is worse than none, because it reads like
protection.

Two rules about what pairing does *not* do:

* **A paired phone gets no permissions.** The credential carries an identity, an
  actor, and a **risk ceiling chosen when the code was minted** — `low` by default, up to
  `critical` if the person at the laptop asks for it — and never a scope list. The
  redeeming phone cannot set or raise `max_risk`; `POST /pair` has no such field. What the
  phone may later ask for comes from `POST /consents` and the policy engine, like any
  other actor. Below `critical` a phone cannot reach `device.terminal.execute` at all,
  because that capability is CRITICAL by definition and risk can only be raised, never
  lowered.
* **Revoking a device invalidates its credentials.** Authentication resolves through
  the identity store, so `POST /devices/{device_id}/revoke` is enough to cut a stolen
  phone off — you do not have to find and revoke each token first.

A request may carry `Authorization: Bearer <token>`. When it does, the actor is the
credential's actor and the request body cannot name a different one; the shared API
key, when configured, is still required. An unknown, expired, or revoked token all
answer `401 unauthorized` with no detail, because which-one-it-was leaks that a
guessed credential is real.

The key material behind all of this comes from `ACTIONMESH_SECRET_KEY`, else a
`0600` file at `ACTIONMESH_SECRET_FILE`, else an ephemeral random key. With an
ephemeral key a restart unpairs every device, so `/pairing/code` answers
`pairing_durable: false` rather than letting you discover it later.

## Realtime event stream (C19d)

Both transports emit the same `MeshEvent` objects the audit chain seals, so what a
phone watches live is the same record it can read back afterwards. Each SSE frame
carries an `id:` line equal to the event's `event_id`.

**Event types.** `execution.started`, `node.started`, `node.completed`,
`execution.progress`, `execution.output`, `approval.required`, `authorization.decided`,
`execution.completed`, `execution.denied`, and `compensation.{unconfirmed,completed,refused}`.
A failed node is a `node.completed` whose `state` is `failed`; a failed execution is an
`execution.completed` whose `state` is `failed` — there is no separate `*.failed` event,
because the state field already carries the distinction and a second name would only be
a second place for the two to disagree.

**Incremental output (`execution.output`, C20).** While a laptop terminal command runs,
its stdout/stderr stream to the authorized observer as `{node_id, device_id, stream,
sequence, chunk, truncated}`. These events are **transient**: they reach only
subscribers connected at that moment, are never sealed into the audit chain, and are
never kept in the replay history — a control plane records decisions and outcomes, not a
copy of whatever a program printed. They are bounded (≤ 4 KiB per chunk, ≤ 64 KiB per
node, then a `truncated` flag) and actor-scoped, so a watcher sees output only for an
execution it could already watch. A phone that reconnects mid-command recovers the
authoritative execution state via `GET /executions/{id}` and is told plainly that
earlier output is not replayed. Output is treated as potentially sensitive: streaming it
does not mean ActionMesh has checked it for secrets — a command can print its own
credentials — so it is live-only, to the authorized observer, and never audited.

Every event has `event_id`, `event_type`, `timestamp`, `execution_id`, `action_id`,
`actor`, and a `payload`. Payloads are **metadata only**: `node.completed` and
`execution.progress` never carry a provider's raw result. For a terminal command that
means no stdout/stderr; for a file read it means no file contents. The full per-node
result view (state, provider, `verified`, `duration_ms`, and a safe projection of the
payload) is on `POST /execute`'s response and `GET /executions/{id}`, filtered through
the same allowlist.

**Inventory rows (C27b).** Six keys — `processes`, `servers`, `projects`, `editors`,
`services`, `entries` — are lists of *rows* rather than payloads, so each row is
re-projected through the same allowlist: only allowlisted **scalar** fields survive, a
string must still be under 120 characters, and a list or dict inside a row is dropped
rather than summarized. One level deep, never two. The row count is capped at 20. Every
other key keeps the old rule: a list becomes `{key}_count` and is never walked. This is
what lets a phone see which process has which issued `process_id` — the only handle by
which it may be stopped — and what a directory listing looks like at all.

**A file body travels as output, not as a result (C28).** `device.file.read` still puts
nothing in the result payload; the safe view strips `content` exactly as before. What
changed is that the provider now emits the bytes it read onto the transient
`execution.output` channel with `stream: "content"`, which was built for exactly this:
live, bounded (4 KiB per chunk, 64 KiB per node), actor-scoped, never audited and never
replayed. So the phone that asked to read a file sees it, the audit trail never does, and
no new route, scope or authority check had to be invented to get there. A binary file
emits nothing at all — a PNG into a `<pre>` is noise wearing someone's filename.

**Which limit stopped a run.** A terminal result carries `timeout_requested_s`,
`timeout_applied_s` and `timeout_clipped`, and a detached process or server record
carries `output_captured`. Both are there because a bound that is not stated reads as a
hung program. The ceiling a command is actually given is the agent's own
(`ACTIONMESH_COMMAND_TIMEOUT_S`), and a caller's `timeout_s` can only lower it, never
raise it: a run stopped at 60s after asking for 600s has to be able to say that the
laptop declined to wait, rather than leave the reader blaming the command.

**Captured logs (`device.process.logs`, C29).** `output_captured` is `false` unless the
operator set `ACTIONMESH_AGENT_LOG_DIR`, and `true` when a launched child is writing to a
`0600` file the agent owns. A file and not a pipe, deliberately: a pipe nobody drains
fills at ~64 KiB and the server blocks in `write`, so a reader that died with its request
would stop the user's machine — a file applies no backpressure, and the log is bounded
afterwards by trimming its front (512 KiB) on every pass over the process table. Reading
it is an ordinary capability — `device.process.logs`, addressed by the issued
`process_id`, never by a path — and its bytes come back over the same transient,
actor-scoped, never-audited channel as a file body, as `stream: "logs"`. The result
payload carries only `{process_id, bytes, lines, truncated}`.

**Scoping.** A stream is pinned to an actor, and only narrows from there:

* a request that presents a **device credential** (`Authorization: Bearer`) — or a
  **ticket** minted from one — receives only events whose `actor` matches;
* `execution_id` and `Last-Event-ID` narrow further, and can never widen the set;
* no credential and no ticket means the **local operator's** view (everything), which
  is the trusted case; when `ACTIONMESH_API_KEY` is set the HTTP middleware rejects
  such a request before it reaches the stream, so a protected port is never anonymous.

**The same rule covers the read surface (C24).** `GET /executions`,
`GET /executions/{id}`, `GET /approvals`, `GET /audit` and
`POST /executions/{id}/cancel` resolve their caller through the one function the stream
already used, and filter or 404 by it. A record is no less sensitive than the events
about it: it names the actions run, the paths touched, the states reached — and an
approval entry carries the action's **parameters**, which is the message body or the
command line. Left unscoped, a phone that could not *watch* another device's execution
could simply fetch it, and any paired device could stop another device's run. A remote
caller with no credential is denied on every one of them, as on the stream; losing a
token can never widen what you can read.

**What a cancellation reports (C31).** `POST /executions/{id}/cancel` sets the flag and
interrupts the provider call the executor is awaiting, then awaits *that* call's own
cleanup before it records anything — so when a reader sees `cancelled`, the command's
process group has already been taken down. It cannot make the past untrue: the action
*was* dispatched, so the node comes back `cancelled` with `verified: null`, an error
that names the effect as unconfirmed, `compensation_required` set and a
`compensation.unconfirmed` event. A cancelled run never reads back as a success and is
never silently retried. A genuine outer cancellation — the server shutting the task
down, not a user pressing Cancel — still propagates instead of being swallowed as an
ordinary stop. Measured from the dashboard: a 60s streaming command cancelled at tick 97
stopped printing at tick 97, `duration_ms` 24309, and both the parent and the grandchild
pid were gone.

**And the decision surface (C25).** `POST /approvals`, `POST /consents`,
`GET /consents` and `POST /devices/{id}/revoke` resolve their caller the same way,
because these are not reads -- they are the guarantees. Before it, any paired phone
could approve another actor's parked action and be handed back that actor's resumed
execution record, could record a consent naming someone else's actor, and could revoke a
device it does not own. Approving is the human-in-the-loop, so *whose human* is the
whole question; the server now answers it, in the same 403/404 shape as everywhere else.

Because `EventSource` cannot send an `Authorization` header, a paired phone calls
`GET /events/stream-ticket` with its bearer token and gets back a random, watch-only
ticket bound to its actor that expires after ~2 minutes. The ticket is reusable until
it expires (so a reconnecting stream can re-present it) and grants nothing except the
right to read the stream — it is not the device credential and never appears in a URL
for any other purpose.

**Reconnect.** `EventSource` resends `Last-Event-ID` automatically; the server replays
only the retained events after that id from its bounded history, then resumes live. If
the id has aged out of the window the whole retained window is replayed instead — a
duplicate the client de-duplicates by `event_id` is safer than a silent gap. After
reconnecting the dashboard also re-reads `GET /executions/{id}` so its view of a running
execution is reconciled against the server's authoritative state, not the last event it
happened to receive.

**Size.** A serialized event larger than 16 KiB has its `payload` replaced with a
`{"truncated": true}` notice; the identity fields survive so the client can still
correlate it. Subscriber queues and retained history are bounded, and a subscriber that
cannot keep up is disconnected rather than allowed to grow the process.

**Events are observational.** Receiving `approval.required` authorizes nothing; granting
still goes through `POST /approvals` and the server-side consent path. No event payload
can carry a grant, a permission, or a risk decision.

## Durability

The default wiring is in-memory. Realtime SSE and WebSocket are implemented (C9),
not "later phases". Set `ACTIONMESH_AUDIT_DB` to persist the audit chain to SQLite,
where it reopens **fail-closed**, and `ACTIONMESH_AUDIT_ANCHOR` to add truncation
detection — see [`audit.md`](audit.md). No endpoint talks to a real provider.

## Automations (C39)

An automation is a **stored plan**, not a standing permission. `POST /automations`
writes a workflow and starts nothing; the body has no field a grant could live in, and
one that carries `grants` or `permissions` is refused outright. Every step is
authorised afresh on every run — against the caller's credential for a manual press,
and against **no grants at all** for a scheduled or event run, because nobody is
present to consent. A workflow that needs a permission therefore fails at 09:00 with
`missing permission(s): [...]` rather than inheriting yesterday's approval.

### What the ticker does, and does not, do

`GET /automations/status` reports the single in-process `asyncio` ticker. There is no
cloud scheduler, no daemon and no queue: a laptop or desktop running this program is
the whole scheduling infrastructure. Two durable mechanisms make an occurrence run **at
most once**, including across a restart:

- `next_run_at` is advanced as part of the same step that claims the occurrence, so a
  workflow with a claimed run is no longer due.
- The run row is unique on `(workflow_id, slot)`, where the slot is the due time. The
  claim is an `INSERT OR IGNORE`; only the caller whose insert took effect proceeds.

An occurrence claimed by a process that died before starting it is reconciled at
startup as **`missed`** — one row, never re-run, with the reason recorded — because a
replay would be a run at a time nobody chose. An occurrence more than `missed_after_s`
late (default 15 minutes) is likewise recorded `missed` with the lateness stated. A
laptop that slept through 09:00 and woke at 15:00 is told so; it is not handed the
morning's job six hours late.

`triggerable_events` in the status and list responses is a **closed list** of the event
types that may start a workflow (`execution.completed`, `execution.denied`,
`execution.device_refused`, `execution.cancelled`, `execution.interrupted`). A
workflow may optionally narrow one of them by `state`, which is the executor's own
verdict — "when the build fails" is `execution.completed` narrowed to `state: failed`,
not a fabricated `execution.failed` event. Matching never reads an event payload: a
provider's output cannot choose what runs next. An event starts a workflow only for
that workflow's own owner.

### Choosing a computer

A step runs on the computer it names. Where the plan names none, the manual run route
supplies **one** reading: the press came from this machine, so the target is the same
declared-local-or-single-online device a VoiceOS conversation with no selection would
use. That answer is never a guess — several online computers, or none, leaves the step
unaimed and the orchestrator refuses it by name. A **scheduled** run supplies no
default at all: a tick has no operator behind it, so an untargeted plan is refused and
reported rather than aimed.

If the named device is offline the step is reported unavailable and **the action is not
sent to any other computer**. `default_device_id` is a fallback for a step that names
nothing; it never overwrites one that names a device.

### Drafts

`POST /automations/draft` reads a sentence into a proposal for review. It always returns
`created: false` and stores nothing. Its steps can come only from an operator-authored
template (`ACTIONMESH_VOICEOS_TASKS`); with no matching template the draft has a
recognised trigger, no steps, and a stated reason. A model is never asked to emit a step
— only, at most, to recognise a schedule — so "create a workflow from this sentence"
cannot introduce an action that the operator did not configure.

## `POST /voiceos/guide` — what the guide measures

The Voice screen lists example phrasings, and the right-hand column beside each one
used to be a hand-typed "supported". It was wrong: on a service with no laptop agent,
several listed phrases matched no rule at all, the page said supported, and pressing
one answered "I could not safely map that". A label nobody measures is a claim.

This route makes it a measurement. The caller sends its own list of phrases — the
page sends the ones it is about to display, so there is one list in the product and
not two that drift — and each is run through the **same** planner object a real turn
uses (`app.state.planner`, with the same registry filter):

```json
{
  "phrases": [
    {"phrase": "tell mom I'll be late", "actions": ["message.send"], "notes": []},
    {"phrase": "show my projects", "actions": [],
     "notes": ["dropped unregistered action type 'device.project.list'"]},
    {"phrase": "book me a table", "actions": [], "notes": ["no rule matched: 'book me a table'"]}
  ]
}
```

The three outcomes are distinct on purpose, because they call for different advice:

- **`actions` non-empty** — the planner routes it, and these are the action types it
  lands on. The page renders that list.
- **`dropped unregistered action type …`** — the *wording* was understood; this build
  does not register the capability that would carry it out. The user is told to enable
  the laptop agent, not that their sentence was unparseable.
- **`no rule matched …`** — no rule recognised this wording. When `/voiceos/status`
  reports `mode: ai_model`, the page softens this to "no built-in rule; the configured
  model may still interpret it", because a live model is a second proposal source —
  and it is still honest, because the guide cannot ask the model without spending a
  call.

Phrases are untrusted body text like any other: bounded to `GUIDE_MAX_PHRASES` (40)
entries of `GUIDE_MAX_PHRASE_CHARS` (200) characters, blank entries refused with a
400, and each string echoed back only as the string that was sent. **The route
proposes nothing, authorizes nothing and runs nothing** — it creates no session and
no execution, which `tests/unit/test_command_guide.py` asserts directly.

## Local Continuum goal

`GET `/continuum`` returns the saved local Goal Contract and its current observation,
if one exists. `POST `/continuum`` validates and saves a typed contract. `POST
`/continuum/check`` requests one observation cycle through the existing ActionMesh
orchestrator. `POST `/continuum/stop-demo`` requests stopping only the dedicated demo
service. These routes are available only to the local desktop service. A risky repair
or stop still pauses for its exact action approval in the normal Approvals flow.

The supported demo invariant is `server_health` for the fixed loopback service. Goal
state distinguishes unavailable or unknown evidence from a verified healthy result;
the planner does not directly execute an action.

## ParallelWorld preview and apply

`POST `/parallelworld/previews`` validates a typed file-operation plan and evaluates
it in a bounded temporary shadow. The real workspace is read to capture a source
snapshot; preview returns metadata and a transient diff. `GET
`/parallelworld/previews`` lists available preview summaries, and `GET
`/parallelworld/previews/{preview_id}`` returns the selected preview metadata and
whether its source snapshot is still current. Preview contents are held in memory
with bounded count and lifetime.

`POST `/parallelworld/previews/{preview_id}/apply`` checks the expected source
snapshot again and submits the stored operations as registered actions through the
normal policy, approval, execution, and independent verification pipeline. Each
operation is authorized separately. Application is sequential, so earlier completed
operations may remain if a later operation fails. A stale preview is refused and must
be generated again. See [the ParallelWorld guide](parallelworld/README.md) for
supported operations and limits.

`POST `/parallelworld/compensations`` undoes one settled operation from a preview at a
person's request, after the apply already succeeded. It loads the operation from the
durable journal and refuses unless the operation settled `verified` and the eligibility
check confirms the file still holds what the apply wrote and the captured original is
still available; a file changed since is a conflict, never an overwrite. The undo is a
new HIGH-risk write, so it runs through the same policy and approval path as the apply
and must be approved. `POST `/parallelworld/compensations/{preview_id}/verify`` re-reads
the file after a compensation is approved, settles its journal entry from the observed
content, and refuses to report a restore the filesystem does not show.
