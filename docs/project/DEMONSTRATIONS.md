# Section 23 demonstrations — what is proven, and by which run

The V7.1 directive names seven product demonstrations (A–G). Each is backed by a
reproducible acceptance script, not a slide. This maps each demonstration to the
script that proves it, how to run it, and the honest acceptance level. "Live" means
a real backend process and real OS resources; "physical" and "external" need hardware
or software this build machine does not have, and are marked as such rather than faked.

Run any script with the project venv:

```
.venv/bin/python scripts/acceptance/<script>.py
```

Each prints PASS/FAIL per check and exits non-zero on failure. They launch their own
uvicorn backend on a free port against a temp profile, so none touches user data.

| Demo | Directive intent | Script | Level | What the run proves |
|---|---|---|---|---|
| **A** Autonomous service guardian | Model → mission → failure → diagnosis → approved repair → verify → receipt → restart | `missionforge_live.py` (MissionForge + restart) and `dependency_recovery_live.py` (3-service chain) | **Live** | 38/38 and 38/38. Project-scoped service mission, real upstream failure, one approved repair, downstream identities unchanged (`proc_0002→proc_0002`), verdict `met`, backend kill+restart keeps `met` and the receipt. Model interpretation is proven separately in `ai_inference_live.py`. |
| **B** Controlled workspace restoration | apply → verify → preview → authorize compensation → restore → refuse over newer change | `realityfork_live.py` | **Live** | 29/29. RF01 restores the original digest, RF02 refuses to overwrite an external change (409), RF03 refuses ineligible/unknown, RF06 refuses path escape and mismatched project. |
| **C** Governed external tools | discover → authorized op → effect → evidence → revoke → deny | `mcp_live.py` (+ `mcp_controlled_server.py`) | **Live** | 16/16. Read-only via policy, verified state change, HIGH-risk parks then unblocks, unapproved DENIED, malformed output refused, timeout, disconnect, revocation. stdio transport; our controlled server, not a vendor server. |
| **D** Reusable intelligent workflow | create → activate → execute → history → version bump → stale auth cannot run changed behavior | `skillforge_live.py` | **Live** | 13/13. Executes through the one pipeline, a version bump is inert until re-activated, a revoked version refuses. |
| **E** Multi-device operation | pairing → scoped action → target-side verification → revocation → replay prevention | `meshlink_live.py` | **Live (software)** / **Physical: blocked** | 16/16 with a separate real remote-agent process over the network protocol: risk-ceiling refusal, grant-denied, exactly-once claim, attribution, revocation→401. A real second physical device (Android companion) is not on this machine. |
| **F** Interoperability | Vantage (requester) → authenticated ActionMesh → policy → approval → execution → evidence | `vantage_bridge_live.py` | **Live (ActionMesh side)** / **External: blocked** | 14/14. Versioned `/bridge/v1` contract, propose→execute→evidence, revoked 401, off-loopback https-only 403, foreign-actor 404, unknown version 409. A live run against the real Vantage repo is not done (separate, unauthorized). |
| **G** Restart and resilience | interrupt at a boundary → restart → reconcile → no duplicate → retrieve evidence → resume/stop | `restart_live.py` and `audit_multiprocess_live.py` | **Live** | 45/45 and 10/10. Kill placed on real bind events (not a sleep); duplicate proposals distinguished from duplicate effects; the shared-audit `seq` collision is fixed and pinned. |

## What "live" required

A positive run on this machine needs a policy file (a grant never authorizes; the
fail-closed default is deny) and, for managed services, `ACTIONMESH_ALLOW_SHELL` in the
child env. Logging in to or installing anything is never required by these scripts.

## Not demonstrated here (and why)

- A model-driven end-to-end run *through the packaged app*: the production transport
  allowlist (`transport.OFFICIAL_ENDPOINTS`) is `https:443` only and cannot express a
  local `http://127.0.0.1:1234`; the model path is proven with the injected loopback
  poster (`ai_inference_live.py`) rather than by weakening that closed list.
- A physical second device (Demo E) and a live Vantage instance (Demo F).
- An AI Studio model provider (Demo F/AI Studio): AI Studio is not present on this machine.
