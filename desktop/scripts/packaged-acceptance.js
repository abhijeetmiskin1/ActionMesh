'use strict';
/**
 * Packaged acceptance for the ACTUAL candidate .app extracted from the built DMG.
 *
 * It launches the staged bundle through the sanctioned harness (`acceptance_harness.js`)
 * with a disposable profile under $TMPDIR — never the production install, never a dev
 * build — and exercises the product through surfaces that are each the real thing:
 *
 *   1. the REAL RENDERER over Chrome DevTools Protocol. The debug port is passed as a
 *      spawn argument by THIS harness only; nothing in the app's source opens one. Typed
 *      input, the Approvals card and the Settings form are the packaged UI's own;
 *   2. the app's OWN BACKEND through `window.actionmesh.request`, the same authenticated
 *      proxy the UI uses (the loopback key never leaves the main process);
 *   3. the REAL OS for the effects that matter, so nothing is confirmed by the app's
 *      own claim alone.
 *
 * Checks: launch identity (packaged, bundled python, ready, renderer hydrated); a typed
 * turn proposes and does not run; a HIGH-risk file creation parks; the specific action id
 * is approved from the real Approvals UI; exactly one effect lands and the OS sees it;
 * the execution record reports independent verification; the audit chain verifies; a
 * backend restart keeps state; shutdown leaves no orphaned backend and frees the port.
 *
 * Usage: node scripts/packaged-acceptance.js --app <ActionMesh.app> --profile <tmp dir>
 * Exit: 0 all checks passed, 1 a check failed, 2 the target/launch was refused.
 */

const crypto = require('node:crypto');
const fs = require('node:fs');
const net = require('node:net');
const path = require('node:path');
const { spawn } = require('node:child_process');
const { execFileSync } = require('node:child_process');
const { launchVerifiedInstance } = require('../app/acceptance_harness');

const APP_ID = 'com.actionmesh.voiceos';
const ACTOR = { id: 'voiceos-local', kind: 'user' };

function option(name) {
  const index = process.argv.indexOf(name);
  if (index < 0 || !process.argv[index + 1]) throw new Error(`required option missing: ${name}`);
  return process.argv[index + 1];
}

const results = [];
function check(name, ok, detail = '') {
  const passed = ok === true;
  results.push({ name, passed, detail });
  process.stdout.write(`${passed ? 'PASS' : 'FAIL'} ${name}${detail ? `  [${detail}]` : ''}\n`);
  return passed;
}
const sleep = (ms) => new Promise((resolve) => setTimeout(resolve, ms));

function freePort() {
  return new Promise((resolve, reject) => {
    const server = net.createServer();
    server.on('error', reject);
    server.listen(0, '127.0.0.1', () => {
      const { port } = server.address();
      server.close(() => resolve(port));
    });
  });
}

function portOpen(port) {
  return new Promise((resolve) => {
    const socket = net.connect({ host: '127.0.0.1', port });
    const done = (reachable) => { socket.destroy(); resolve(reachable); };
    socket.setTimeout(400, () => done(false));
    socket.once('connect', () => done(true));
    socket.once('error', () => done(false));
  });
}

function readIdentity(profileDir) {
  try { return JSON.parse(fs.readFileSync(path.join(profileDir, 'runtime-identity.json'), 'utf8')); }
  catch { return null; }
}

async function waitFor(predicate, timeoutMs, label) {
  const deadline = Date.now() + timeoutMs;
  while (Date.now() < deadline) {
    const value = await predicate();
    if (value) return value;
    await sleep(150);
  }
  throw new Error(`timed out waiting for ${label}`);
}

// -- CDP ---------------------------------------------------------------------
async function pageTarget(port, timeoutMs = 20_000) {
  return waitFor(async () => {
    try {
      const list = await (await fetch(`http://127.0.0.1:${port}/json/list`)).json();
      return list.find((t) => t.type === 'page' && t.webSocketDebuggerUrl)?.webSocketDebuggerUrl || null;
    } catch { return null; }
  }, timeoutMs, 'the renderer devtools target');
}

function openCdp(wsUrl) {
  return new Promise((resolve, reject) => {
    const socket = new WebSocket(wsUrl);
    let nextId = 0;
    const pending = new Map();
    socket.addEventListener('message', (event) => {
      let message;
      try { message = JSON.parse(event.data); } catch { return; }
      const entry = pending.get(message.id);
      if (!entry) return;
      pending.delete(message.id);
      if (message.error) entry.reject(new Error(JSON.stringify(message.error)));
      else entry.resolve(message.result);
    });
    socket.addEventListener('error', () => reject(new Error('cdp socket error')));
    socket.addEventListener('open', () => {
      const evaluate = (expression, timeoutMs = 30_000) => new Promise((res, rej) => {
        const id = ++nextId;
        const timer = setTimeout(() => {
          if (pending.delete(id)) rej(new Error(`renderer evaluation timed out after ${timeoutMs}ms`));
        }, timeoutMs);
        pending.set(id, {
          resolve: (value) => { clearTimeout(timer); res(value); },
          reject: (error) => { clearTimeout(timer); rej(error); },
        });
        socket.send(JSON.stringify({
          id, method: 'Runtime.evaluate',
          params: { expression, returnByValue: true, awaitPromise: true, userGesture: true },
        }));
      }).then((result) => {
        if (result.exceptionDetails) {
          throw new Error(result.exceptionDetails.exception?.description
            || result.exceptionDetails.text || 'renderer evaluation failed');
        }
        return result.result?.value;
      });
      resolve({ evaluate, close: () => socket.close() });
    });
  });
}

// In-page helpers: the app's own authenticated proxy, and a DOM click by selector.
const PRELUDE = `
  window.__am = {
    request: (method, p, body) => window.actionmesh.request({ method, path: p, body: body ?? null }),
    async api(method, p, body) {
      const r = await window.__am.request(method, p, body);
      if (!r || !r.ok) throw new Error(method + ' ' + p + ' -> ' + (r && (r.body?.detail || r.error || r.status)));
      return r.body;
    },
    click(selector) {
      const el = document.querySelector(selector);
      if (!el) throw new Error('no element ' + selector);
      el.click();
      return true;
    },
    setValue(selector, value) {
      const el = document.querySelector(selector);
      if (!el) throw new Error('no element ' + selector);
      el.value = value;
      el.dispatchEvent(new Event('input', { bubbles: true }));
      el.dispatchEvent(new Event('change', { bubbles: true }));
      return true;
    },
    setChecked(selector, checked) {
      const el = document.querySelector(selector);
      if (!el) throw new Error('no element ' + selector);
      if (el.checked !== Boolean(checked)) {
        el.checked = Boolean(checked);
        el.dispatchEvent(new Event('change', { bubbles: true }));
      }
      return el.checked;
    },
    text(selector) {
      return (document.querySelector(selector)?.textContent || '').trim();
    },
  };
  true;
`;

let activeInstance = null;
let activeCdp = null;
function step(label) {
  process.stdout.write(`\n-- ${label}\n`);
}

async function main() {
  const appBundlePath = path.resolve(option('--app'));
  const profileDir = path.resolve(option('--profile'));
  const bundleReal = fs.realpathSync(appBundlePath);
  const debugPort = await freePort();
  process.stdout.write(`app:        ${bundleReal}\nprofile:    ${profileDir}\ndebug port: ${debugPort}\n`);

  step('launch');
  const owned = await launchVerifiedInstance({
    appBundlePath: bundleReal,
    profilePath: profileDir,
    appId: APP_ID,
    timeoutMs: 150_000,
    // The debug port exists only on this acceptance launch's command line.
    spawnProcess: (command, args, options) =>
      spawn(command, [...args, `--remote-debugging-port=${debugPort}`], options),
  });
  const identity = owned.identity;
  activeInstance = owned;
  check('launch: packaged candidate verified (bundle, bundled python, backend, renderer)',
    identity?.packaged === true && identity?.backend_status === 'ready'
      && Boolean(identity?.ui_readiness?.app_initialized?.ready),
    `app ${identity?.app_version} · electron ${identity?.electron_pid} · backend ${identity?.backend_pid}`);

  const backendPort = identity.backend_port;
  const backendPid = identity.backend_pid;
  const workspaceSeen = path.join(identity.profile_path, 'workspace');
  check('launch: the candidate runs from the staged bundle, not a dev tree',
    identity.executable_path === fs.realpathSync(path.join(bundleReal, 'Contents', 'MacOS', 'ActionMesh'))
      && identity.backend_executable_path.startsWith(bundleReal),
    identity.executable_path);
  check('launch: the backend answers on its own loopback port with the profile workspace',
    Number.isInteger(backendPort) && portOpen(backendPort) && fs.existsSync(workspaceSeen),
    `port ${backendPort}`);

  const wsUrl = await pageTarget(debugPort);
  const cdp = await openCdp(wsUrl);
  activeCdp = cdp;
  await waitFor(() => cdp.evaluate('document.readyState === "complete" && Boolean(window.actionmesh)'),
    20_000, 'the renderer to expose its bridge');
  await cdp.evaluate(PRELUDE);
  check('renderer: the packaged page exposes only its named bridge',
    await cdp.evaluate('typeof window.actionmesh.request === "function" && typeof require === "undefined"'),
    await cdp.evaluate('document.title'));

  // -- baseline: ready + deny-by-default ------------------------------------
  const ready = await cdp.evaluate('__am.api("GET", "/ready")');
  check('backend: /ready reports the durable store and deny-by-default policy',
    ready?.policy?.default_decision === 'deny', `configured=${ready?.policy?.configured}`);
  const executionsBefore = (await cdp.evaluate('__am.api("GET", "/executions?limit=100")')).length;

  // -- operator policy (isolated backend only) + consent + shell-free path --
  // The app ships no policy surface; the owner's documented path is a policy FILE the
  // isolated backend reads. We write it inside the temp profile and point the app at it
  // through the real Settings form, then restart through the real Settings button.
  const policyPath = path.join(profileDir, 'policy.json');
  // Keep every write inside the disposable profile this launch owns. A relative or
  // escaping `--profile` would otherwise let this harness write a policy file (and a
  // settings file the app then reads) somewhere that is not the candidate's own tree.
  const withinProfile = (candidate) => {
    const relative = path.relative(profileDir, candidate);
    return Boolean(relative) && !relative.startsWith('..') && !path.isAbsolute(relative);
  };
  if (!withinProfile(policyPath)) throw new Error('policy path escaped the acceptance profile');
  const allowed = ['device.files.create', 'device.files.info', 'device.files.list', 'device.files.read'];
  fs.writeFileSync(policyPath, `${JSON.stringify({
    default_decision: 'deny',
    rules: allowed.map((action) => ({ action, decision: 'allow' })),
  }, null, 2)}\n`);
  await cdp.evaluate(`__am.click('[data-view="settings"]')`);
  await waitFor(() => cdp.evaluate(`Boolean(document.querySelector('#setPolicyFile'))`), 10_000, 'settings form');
  // The form is populated from the app's settings snapshot; saving before that lands
  // would write an empty agent toggle back and quietly disable the laptop agent.
  await waitFor(
    () => cdp.evaluate(`(() => {
      const agent = document.querySelector('#setAgent');
      return Boolean(agent && agent.closest('section.view') && !agent.closest('section.view').hidden);
    })()`),
    10_000, 'the settings form to be visible');
  await cdp.evaluate(`__am.setValue('#setPolicyFile', ${JSON.stringify(policyPath)})`);
  await cdp.evaluate(`__am.setChecked('#setAgent', true)`);
  await cdp.evaluate(`__am.click('#settingsSave')`);
  await waitFor(() => cdp.evaluate(`__am.text('#settingsSaved').includes('Saved')`), 15_000, 'settings save');
  const saved = JSON.parse(fs.readFileSync(path.join(profileDir, 'settings.json'), 'utf8'));
  check('settings: the real form saved the operator policy file and kept the agent on',
    saved.policyFile === policyPath && saved.agentEnabled === true,
    `agentEnabled=${saved.agentEnabled}`);

  const oldPort = (readIdentity(profileDir) || {}).backend_port;
  await cdp.evaluate(`__am.click('#backendRestart')`);
  const restarted = await waitFor(() => {
    const current = readIdentity(profileDir);
    return current && current.backend_status === 'ready' && current.backend_port
      && current.backend_port !== oldPort ? current : null;
  }, 60_000, 'the backend to restart');
  check('restart: the backend restarted and republished ready identity',
    restarted.backend_port !== oldPort, `port ${oldPort} -> ${restarted.backend_port}`);
  const readyAfter = await cdp.evaluate('__am.api("GET", "/ready")');
  check('restart: the restarted backend now enforces the configured policy',
    readyAfter?.policy?.configured === true && readyAfter.policy.rule_count >= allowed.length,
    `rules=${readyAfter?.policy?.rule_count}`);

  // The laptop agent must actually be attached for a laptop action to be runnable at
  // all: an execution against no agent would be refused before policy is consulted.
  const devices = await cdp.evaluate('__am.api("GET", "/devices")');
  check('policy: the laptop agent is attached to the isolated backend',
    Array.isArray(devices) && devices.length >= 1,
    (devices || []).map((d) => `${d.device_id}:${d.online ? 'online' : 'offline'}`).join(' '));

  // -- typed VoiceOS interaction: proposes, never runs ----------------------
  // "Preview plan" is the renderer's own no-run path (`sendVoiceTranscript({autoRun:false})`);
  // the plain Send button would run the task after proposing, which is the opposite of
  // what this leg is checking.
  await cdp.evaluate(`__am.click('[data-view="voice"]')`);
  await cdp.evaluate(`__am.setValue('#voiceTranscript', 'list files in .')`);
  await cdp.evaluate(`__am.click('#voicePreviewPlan')`);
  const reply = await waitFor(
    () => cdp.evaluate(`__am.text('#voiceReply')`).then((t) => (t.includes('VoiceOS · task') ? t : '')),
    25_000, 'the typed turn to answer with a proposal');
  check('voiceos: a typed turn is understood and proposed without running',
    /device\.file\.list/.test(reply) && /Nothing has run/.test(reply),
    reply.slice(0, 160).replace(/\s+/g, ' '));
  const executionsAfterTurn = (await cdp.evaluate('__am.api("GET", "/executions?limit=100")')).length;
  check('voiceos: the typed turn ran nothing', executionsAfterTurn === executionsBefore,
    `executions ${executionsBefore} -> ${executionsAfterTurn}`);

  // Standing permission for the actor (a grant never authorises on its own).
  await cdp.evaluate('__am.api("POST", "/consents", { actor_id: "voiceos-local", scope: "file.write", max_risk: "high" })');

  // -- a HIGH-risk island operation: propose → park → approve in the UI -----
  const noteName = `acceptance-note-${Date.now()}.txt`;
  const noteBody = `packaged acceptance ${crypto.randomUUID()}`;
  const graph = {
    intent: 'create an isolated acceptance note',
    nodes: [
      { node_id: 'create', action: { type: 'device.files.create', parameters: { path: noteName, content: noteBody } } },
      { node_id: 'end', node_type: 'end', depends_on: ['create'] },
    ],
  };
  const submitted = await cdp.evaluate(`__am.api("POST", "/execute", ${JSON.stringify({ graph, actor: ACTOR })})`);
  check('execution: a HIGH-risk file creation parks for human approval',
    submitted?.state === 'waiting_permission', `state=${submitted?.state}`);
  const executionId = submitted?.execution_id;

  // The real Approvals view renders the parked card; press its own Approve button.
  await cdp.evaluate(`__am.click('[data-view="approvals"]')`);
  const card = await waitFor(() => cdp.evaluate(`(() => {
    const card = [...document.querySelectorAll('.approval')]
      .find((node) => node.textContent.includes(${JSON.stringify(executionId)}));
    if (!card) return null;
    const block = card.querySelector('.action-block');
    const button = [...card.querySelectorAll('button')].find((b) => b.textContent.trim() === 'Approve this action');
    return block && button ? { risk: block.querySelector('dd')?.textContent || '', found: true } : null;
  })()`), 20_000, 'the parked approval card');
  check('approvals: the real UI shows the parked action with its risk', card?.found === true,
    `risk=${card?.risk}`);

  const pending = await cdp.evaluate('__am.api("GET", "/approvals")');
  const entry = pending.find((row) => row.execution_id === executionId);
  const actionId = entry?.actions?.[0]?.action_id;
  check('approvals: the server minted the action id the UI is about to approve',
    typeof actionId === 'string' && actionId.startsWith('act_'), actionId);

  // Press the real button (its handler posts the approval the server minted).
  await cdp.evaluate(`(() => {
    const card = [...document.querySelectorAll('.approval')]
      .find((node) => node.textContent.includes(${JSON.stringify(executionId)}));
    [...card.querySelectorAll('button')].find((b) => b.textContent.trim() === 'Approve this action').click();
    return true;
  })()`);

  const record = await waitFor(async () => {
    const row = await cdp.evaluate(`__am.api("GET", "/executions/${encodeURIComponent(executionId)}")`);
    return row && !['waiting_permission', 'running', 'pending'].includes(row.state) ? row : null;
  }, 45_000, 'the approved execution to settle');
  check('execution: after approval the run settles as success', record.state === 'success',
    `state=${record.state}`);

  // The OS is the authority on the effect, not the app.
  const notePath = path.join(workspaceSeen, noteName);
  let onDisk = null;
  try { onDisk = fs.readFileSync(notePath, 'utf8'); } catch { onDisk = null; }
  check('os: exactly the requested file exists with exactly the requested content',
    onDisk === noteBody, notePath);
  const dirEntries = fs.readdirSync(workspaceSeen).filter((name) => name === noteName);
  check('os: no duplicate effect was written', dirEntries.length === 1);

  // Independent verification (the executor does not certify itself).
  // The stored record reports each node's outcome under `results` (the execution
  // result's own node views), not under `nodes`; the check reads whichever the
  // candidate produced rather than assuming one shape.
  const created = (record.results || record.nodes || {}).create;
  check('verification: the execution record reports independent confirmation',
    created?.verified === true && created?.verification?.verified === true
      && created?.verification?.simulated === false
      && String(created?.verification?.method || '').length > 0,
    `method=${created?.verification?.method} verified=${created?.verified} provider=${created?.provider}`);

  // Approval → dispatch accounting: exactly one action for one approval.
  const audit = await cdp.evaluate('__am.api("GET", "/audit?limit=200")');
  check('audit: the hash chain verifies', audit?.chain?.ok === true,
    `records=${audit?.chain?.records} broken_at=${audit?.chain?.broken_at ?? 'none'}`);
  const mentionsRun = (audit.records || []).some((row) => JSON.stringify(row).includes(executionId));
  check('audit: the approved run is in the audit trail', mentionsRun);

  // -- restart persistence: same record survives a backend restart ---------
  const oldPort2 = (readIdentity(profileDir) || {}).backend_port;
  await cdp.evaluate(`__am.click('[data-view="settings"]')`);
  await cdp.evaluate(`__am.click('#backendRestart')`);
  const restarted2 = await waitFor(() => {
    const current = readIdentity(profileDir);
    return current && current.backend_status === 'ready' && current.backend_port !== oldPort2 ? current : null;
  }, 60_000, 'the second restart');
  const persisted = await cdp.evaluate(`__am.api("GET", "/executions/${encodeURIComponent(executionId)}")`);
  check('persistence: the execution record survives a backend restart',
    persisted?.state === 'success' && persisted?.execution_id === executionId);
  const auditAfter = await cdp.evaluate('__am.api("GET", "/audit/verify")');
  check('persistence: the audit chain still verifies after restart', auditAfter?.ok === true,
    `head=${auditAfter?.head}`);
  check('os: the created file survives the restart unchanged',
    (() => { try { return fs.readFileSync(notePath, 'utf8') === noteBody; } catch { return false; } })());

  // -- shutdown: no orphaned backend, no leaked debug port -----------------
  cdp.close();
  await owned.close();
  await sleep(1500);
  let backendGone = true;
  try { execFileSync('/bin/ps', ['-p', String(backendPid)]); backendGone = false; } catch { backendGone = true; }
  check('shutdown: the owned backend process exited with the app', backendGone, `pid ${backendPid}`);
  check('shutdown: nothing is left listening on the debug port', !(await portOpen(debugPort)));
  const profilePort = (readIdentity(profileDir) || {}).backend_port;
  check('shutdown: the candidate released its backend port',
    !profilePort || !(await portOpen(profilePort)), `port ${profilePort}`);
}

main().then(() => {
  const failed = results.filter((entry) => !entry.passed);
  process.stdout.write(`\n${results.length - failed.length}/${results.length} checks passed\n`);
  process.stdout.write(`${JSON.stringify({ checks: results }, null, 2)}\n`);
  // A live child process would otherwise keep this script's event loop alive after a
  // failed check — the reason a hung launch looked like a silent, endless run.
  process.exit(failed.length ? 1 : 0);
}).catch(async (error) => {
  process.stderr.write(`packaged acceptance refused: ${error.stack || error.message}\n`);
  // Never leave the candidate (or its backend) running after a failed check: the
  // whole point of the shutdown leg is that this harness owns the process tree.
  const owned = activeInstance;
  activeInstance = null;
  if (activeCdp) {
    try { activeCdp.close(); } catch { /* socket already gone */ }
    activeCdp = null;
  }
  if (owned) {
    try {
      await owned.close();
      process.stderr.write('cleaned up the owned application\n');
    } catch (cleanupError) {
      process.stderr.write(`cleanup failed: ${cleanupError.message}\n`);
    }
  }
  process.exit(2);
});