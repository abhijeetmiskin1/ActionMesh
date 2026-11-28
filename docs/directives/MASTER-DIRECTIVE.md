# ActionMesh Universal — standing development directive

This is the durable copy of the master directive (V8.6 → V10.0). It lives in the
repository so it survives context compaction, agent handoffs and session boundaries; a
new session does not need the user to paste it again.

End state: a working ActionMesh Universal platform — persistent autonomous execution,
secure permissions, actual intelligence, independent verification, recoverable
operations, reusable missions, computer control, connected devices, a coherent native
application, and a verified packaged release.

## Non-negotiable rules

One authoritative implementation each of: capability registry, permission engine,
approval system, execution engine, provider gateway, orchestration runtime, mission
lifecycle, project and device registries, resource identity, verification, audit and
receipts, and one persistent store per responsibility. Extend these; never duplicate
because an integration is inconvenient.

Never:

- Give a model unrestricted execution authority, or let a specialist manufacture
  permission.
- Add an unrestricted shell executor, or bypass policy through an internal call.
- Treat localhost as proof of local inference.
- Send confidential content to a remote provider without authorization.
- Store credentials in logs or ordinary project state.
- Reuse an approval for materially changed operations, or for a different resource.
- Replay an uncertain external effect automatically.
- Overwrite newer user changes during compensation.
- Disable security checks — including for benchmarks or to make acceptance pass.
- Bypass macOS permission dialogs, or install/publish without authorization.
- Fabricate model output, receipts, device presence or successful state.
- Delete tests to hide a regression, or overwrite a module without reading its callers.
- Use destructive Git operations on uncommitted work.
- Merge ActionMesh and Vantage; they stay separate projects.

## Working method (learned the hard way)

The recurring failure in this project has been: a module exists, unit tests pass, no
production caller exists, and the first real integration reveals a signature mismatch.
So for every integration: find the real caller, read the real interface, connect it,
run a focused check, exercise the actual application path, then add regression coverage.

Trace before editing. A `str.replace` that silently misses has cost whole sessions —
verify each consequential edit through its diff. When a tool call returns malformed
markup instead of a result, treat execution as unconfirmed and inspect the filesystem.

Negative controls only for high-impact invariants (authorization, durability, budget,
duplicate dispatch, ownership, verification, compensation), using an isolated copy, and
confirm the mutation actually applied.

Focused tests during development; one broader regression at a justified integration
boundary. Do not re-run unchanged suites.

## Requirement order

1. **Approval-driven autonomy** — managed-service recovery end to end, real pending
   approval, no pre-approval side effect, approved execution, independent verification.
2. **Durable runtime** — restart while awaiting approval, after reservation, after the
   external effect; stale-state protection; ownership fencing; resource contention.
3. **Cancellation and revocation** — actual absence of unauthorized side effects.
4. **Intelligence** — CausalXRay incidents, ResourceGraph dependencies,
   dependency-aware recovery, ProofRoute receipts.
5. **RealityFork** — actual apply and compensation, conflict preservation.
6. **MissionForge** — typed templates that compile into the existing mission lifecycle.
7. **Visual Intelligence, VoiceOS, Evidence Memory, Capability SDK, MCP, SkillForge,
   AgentArena runtime, adaptive routing, MeshLink, Vantage Bridge.**
8. **ActionMesh Universal UI, security hardening, performance, packaged release.**

## Evidence categories

`VERIFIED_SOURCE`, `VERIFIED_UNIT`, `VERIFIED_INTEGRATION`, `VERIFIED_TRANSPORT`,
`VERIFIED_LIVE`, `VERIFIED_RESTART`, `VERIFIED_NATIVE_UI`, `VERIFIED_REAL_MODEL`,
`VERIFIED_EMULATOR`, `VERIFIED_PHYSICAL_DEVICE`, `VERIFIED_PACKAGED`, `PARTIAL`,
`EXTERNAL_PREREQUISITE`, `DEFERRED`, `FAILED`.

Never promote a weaker category into a stronger one. A synthetic HTTP server is
transport acceptance, not model inference. An in-process round trip is not a restart.
A stored record is not a working feature.

## Where to resume

`docs/project/MASTER-CHECKPOINT.md` records the current commit, what is verified, the
acceptance environment each check needs, open defects, and the next executable
requirement. Read it first.