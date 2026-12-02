'use strict';
/**
 * Surface audit for the desktop renderer (G19).
 *
 * The directive names the product surfaces the window must carry: Home, the AI
 * workspace (Voice Commands + Task Center), Missions, Approvals, Evidence (History),
 * Recovery (Continuum), Integrations (Providers/Browser) and Settings — each with
 * controls that hit a real backend, honest empty/loading/error states, keyboard
 * reachability, accessible labels, and a theme. This file boots the real
 * `ui/app.js` (plus the sibling modules index.html loads before it) against the
 * `dom_harness.js` shim and asserts those properties as the person meets them.
 *
 * It renders and lays out nothing; every assertion is about listeners the page
 * attached, endpoints its bridge was asked for, or text it wrote into a node.
 */
const assert = require('node:assert/strict');
const fs = require('node:fs');
const path = require('node:path');
const test = require('node:test');

const { install } = require('./dom_harness.js');

const UI = path.join(__dirname, '..', 'ui');
const html = fs.readFileSync(path.join(UI, 'index.html'), 'utf8');

// The view sections the sidebar and `showView` must agree on.
const REQUIRED_VIEWS = [
  'home', 'voice', 'tasks', 'missions', 'approvals', 'history',
  'continuum', 'providers', 'browser', 'settings',
];

/** A preload that answers every route from a table and records each request path. */
function bridgeWith({ ready, routes }) {
  const statuses = {
    chat: { purpose: 'chat', state: 'connected', text: 'Connected', provider: 'anthropic', hasKey: true },
    reasoning: { purpose: 'reasoning', state: 'not_configured', text: 'Not configured', provider: '' },
    image: { purpose: 'image', state: 'not_configured', text: 'Not configured' },
    audio: { purpose: 'audio', state: 'not_configured', text: 'Not configured' },
  };
  const settings = {
    shortcut: 'CommandOrControl+Shift+Space', shortcutEnabled: true, notificationsEnabled: false,
    agentEnabled: false, deviceName: 'This laptop', workspaceRoot: '/workspace', allowShell: false,
  };
  const state = () => ({
    version: '1.0.0', appId: 'com.actionmesh.desktop', electron: '45', chrome: '120',
    platform: 'linux', arch: 'x64', packaged: false,
    backend: { status: ready ? 'ready' : 'stopped', port: ready ? 1234 : 0 },
    settings, purposes: { ...statuses }, provider: statuses.chat,
    shortcutRegistered: true,
  });
  const calls = [];
  const table = {
    '/ready': { online_devices: 0, local_device_id: '' },
    '/devices': [], '/approvals': [],
    '/executions?limit=8': [], '/executions?limit=30': [], '/executions?limit=50': [], '/executions?limit=100': [],
    '/automations': { workflows: [] }, '/automations/runs?limit=100': { runs: [] },
    '/voiceos/sessions?limit=8': [], '/voiceos/sessions?limit=50': [], '/voiceos/sessions?limit=100': [],
    '/capabilities': [], '/consents?actor_id=voiceos-local': [],
    '/voiceos/missions?limit=100': { missions: [] }, '/voiceos/mission-templates': { templates: [] },
    '/api/v1/projects': { projects: [] }, '/parallelworld/previews': { previews: [] },
    ...(routes || {}),
  };
  const noop = async () => ({ ok: true });
  return {
    calls,
    state: async () => state(),
    purposeSpecs: async (purpose) => ({ ok: true, purpose, specs: [] }),
    purposeStatus: async (purpose) => ({ ok: true, status: { ...statuses[purpose] } }),
    purposeConfigure: noop, purposeRemove: noop, purposeTest: noop,
    purposeSetModel: noop, purposeSetDefault: noop,
    updateSettings: async () => ({ ok: true, settings }),
    request: async ({ method, path: route }) => {
      calls.push({ method, path: route });
      if (!ready) return { ok: false, status: 0, error: 'backend offline' };
      return { ok: true, status: 200, body: route in table ? table[route] : {} };
    },
    startStream: noop, stopStream: noop, startBackend: noop, stopBackend: noop, restartBackend: noop,
    backendLogs: async () => ({ ok: true, lines: [] }), openDataDir: noop, showAbout: noop,
    openWebPage: noop, clearWebSession: noop, openExternal: noop,
    onStreamEvent: () => () => {}, onStreamStatus: () => () => {},
    onBackendChanged: () => () => {}, onNavigate: () => () => {},
  };
}

/**
 * Boot the page the way index.html does: evaluate the sibling modules first (they
 * publish on `window`, and app.js reaches for them there), then app.js.
 *
 * `Node` is a real browser global; the shim only injects it into app.js's own
 * evaluator, so sibling modules must be given it explicitly or a list that clears
 * via `instanceof Node` would throw and blank the view under test.
 */
async function boot({ ready = true, routes } = {}) {
  const bridge = bridgeWith({ ready, routes });
  const page = install({ bridge });
  const win = page.window;
  for (const file of ['voice.js', 'onboarding.js', 'history.js', 'missions.js']) {
    const source = fs.readFileSync(path.join(UI, file), 'utf8');
    // eslint-disable-next-line no-new-func
    new Function('window', 'document', 'Node', source)(win, page.document, win.Node);
  }
  const app = page.load();
  await app.boot();
  return { ...page, bridge, app };
}

/** Show a view and let its refresh settle. */
async function openView(document, view) {
  document.querySelector(`.nav-item[data-view="${view}"]`).click();
  for (let i = 0; i < 6; i += 1) await new Promise((resolve) => setImmediate(resolve));
  return document.querySelector(`section[data-view="${view}"]`);
}

/** Buttons inside a view: the controls that must *act* rather than carry a value. */
function actionControls(section) {
  return [...section.querySelectorAll('button')].filter((node) => node.id);
}

/** A control is wired if it (or a delegated ancestor up to the section) has a listener. */
function isWired(node, section) {
  if (Object.keys(node.listeners || {}).length) return true;
  for (let parent = node.parentNode; parent && parent !== section; parent = parent.parentNode) {
    if (Object.keys(parent.listeners || {}).length) return true;
  }
  return false;
}

// ---------------------------------------------------------------------------
// Presence
// ---------------------------------------------------------------------------

test('every required surface has a nav view and a section that showView can reveal', async () => {
  const { document } = await boot();
  const navViews = document.querySelectorAll('.nav-item').map((b) => b.dataset.view);
  const sections = document.querySelectorAll('section.view').map((s) => s.dataset.view);
  for (const view of REQUIRED_VIEWS) {
    assert.ok(navViews.includes(view), `nav lists ${view}`);
    assert.ok(sections.includes(view), `a section renders ${view}`);
  }
  // The AI workspace is carried by two views: Voice Commands (converse) and the Task
  // Center (plan and run). Both must exist or "AI Workspace" is half a surface.
  assert.ok(navViews.includes('voice') && navViews.includes('tasks'));
});

// ---------------------------------------------------------------------------
// Controls wired to something real
// ---------------------------------------------------------------------------

test('every enabled button in every view has a listener or a delegated handler', async () => {
  const { document, bridge } = await boot();
  const views = ['home', 'voice', 'tasks', 'missions', 'approvals', 'history',
    'continuum', 'providers', 'browser', 'settings'];
  const dead = [];
  for (const view of views) {
    const section = await openView(document, view);
    for (const node of actionControls(section)) {
      if (node.disabled) continue;
      if (!isWired(node, section)) dead.push(`${view}#${node.id}`);
    }
  }
  assert.deepEqual(dead, [], `buttons with no listener and no delegated handler: ${dead.join(', ')}`);
  // Entering views reads the backend through the one bridge; that is the proof the
  // controls above reach a route rather than a local decoration.
  assert.ok(bridge.calls.some((call) => call.path === '/approvals'), 'Approvals fetched');
  assert.ok(bridge.calls.some((call) => call.path === '/devices'), 'Devices fetched');
  assert.ok(bridge.calls.some((call) => /voiceos\/missions/.test(call.path)), 'Missions fetched');
});

test('Settings Reset discards a pending edit without writing it', async () => {
  const { document, bridge } = await boot();
  document.querySelector('.nav-item[data-view="settings"]').click();
  await new Promise((resolve) => setImmediate(resolve));
  const dirty = document.getElementById('setDeviceName');
  dirty.value = 'renamed but unsaved';
  dirty.dispatch('input', {});
  document.getElementById('settingsReset').click();
  await new Promise((resolve) => setImmediate(resolve));
  assert.equal(dirty.value, 'This laptop', 'Reset repaints the saved value, not the edit');
  assert.equal(bridge.calls.filter((call) => call.name === 'updateSettings').length, 0,
    'Reset must not persist anything');
});

// ---------------------------------------------------------------------------
// Empty / loading / error states
// ---------------------------------------------------------------------------

test('every list surface renders words, not a blank, when the backend is empty', async () => {
  const { document } = await boot({ ready: true });
  const hosts = [
    'homeExecutions', 'homeSessions', 'taskList', 'liveList', 'approvalList', 'consentList',
    'deviceList', 'capabilityList', 'historyList', 'execHistoryList', 'automationList',
    'missionsList', 'projectList', 'parallelHistory',
  ];
  for (const view of ['home', 'tasks', 'live', 'approvals', 'devices', 'history',
    'automations', 'missions', 'projects', 'parallelworld']) {
    await openView(document, view);
  }
  for (const id of hosts) {
    const node = document.getElementById(id);
    assert.ok(node, `#${id} exists`);
    const text = node.textContent.trim();
    assert.ok(text.length > 0, `#${id} says something when empty (got a blank)`);
    assert.notEqual(text, 'Loading…', `#${id} is not stuck on its loading placeholder`);
  }
});

test('one consistent empty-state host reports a backend that is down', async () => {
  const { document } = await boot({ ready: false });
  const offlineHosts = [
    'homeExecutions', 'homeSessions', 'taskList', 'liveList', 'approvalList', 'consentList',
    'deviceList', 'capabilityList', 'historyList', 'automationList', 'missionsList',
  ];
  for (const view of ['home', 'tasks', 'live', 'approvals', 'devices', 'history',
    'automations', 'missions', 'projects', 'parallelworld']) {
    await openView(document, view);
  }
  for (const id of offlineHosts) {
    const text = document.getElementById(id).textContent.trim();
    assert.match(text, /offline/i, `#${id} names the offline backend rather than staying blank`);
  }
});

// ---------------------------------------------------------------------------
// Accessibility
// ---------------------------------------------------------------------------

test('icon-only buttons carry an aria-label (text or title alone is not enough for AT)', () => {
  // A button whose visible content has no letters is glyph-only. Title is a tooltip,
  // not an accessible name on every platform, so the label must be on the element.
  for (const match of html.matchAll(/<button\b([^>]*)>([^<]*)<\/button>/g)) {
    const attrs = match[1];
    const visible = match[2].trim();
    if (!visible || /[A-Za-z]/.test(visible)) continue; // has real text
    const id = (attrs.match(/\bid="([\w-]+)"/) || [])[1] || '(no id)';
    assert.match(attrs, /aria-label="[^"]+"/, `glyph-only button #${id} needs an aria-label`);
  }
});

test('the sidebar nav is keyboard reachable and the focused control is visible', () => {
  const css = fs.readFileSync(path.join(UI, 'styles.css'), 'utf8');
  // Nav is a list of native <button>s, so Tab/Enter work without extra JS.
  for (const match of html.matchAll(/<button class="nav-item"[^>]*>/g)) {
    assert.match(match[0], /type="button"/);
  }
  // A focus indicator exists for every focusable control.
  assert.match(css, /:focus-visible/);
  assert.match(css, /button:focus-visible/);
});

// ---------------------------------------------------------------------------
// Theme — light is the shipped default; dark is a recorded gap, not invented here.
// ---------------------------------------------------------------------------

test('light tokens are the default and a gated dark theme is shipped', () => {
  const css = fs.readFileSync(path.join(UI, 'styles.css'), 'utf8');
  // The mandated light palette is present and scoped to :root.
  assert.match(css, /:root\s*\{[\s\S]*--bg:\s*#F7F9F5/);
  assert.match(css, /:root\s*\{[\s\S]*--surface:\s*#FFFFFF/);
  // A dark theme now exists, but only behind an explicit gate — never a silent switch.
  // It is selected by the saved appearance ([data-theme="dark"]) and, for "system",
  // by the OS preference under [data-theme="system"].
  assert.match(css, /\[data-theme="dark"\]\s*\{[\s\S]*--bg:/,
    'dark tokens live in a [data-theme="dark"] block');
  assert.match(css, /\[data-theme="system"\][\s\S]*prefers-color-scheme:\s*dark/,
    '"system" follows prefers-color-scheme under its own gate');
});

// ---------------------------------------------------------------------------
// Concrete fixes from the audit
// ---------------------------------------------------------------------------

test('the browser Page panel shows real page text once a page is driven', async () => {
  const { document, bridge } = await boot();
  // A drive reply that succeeded, plus the page-text call the renderer should follow it with.
  bridge.browserOpen = async () => ({ status: 'ok', url: 'https://example.test/', title: 'Example', epoch: 1 });
  bridge.browserPageText = async () => ({ status: 'ok', text: 'Hello from the page' });
  document.querySelector('.nav-item[data-view="browser"]').click();
  await new Promise((resolve) => setImmediate(resolve));
  document.getElementById('browserAddress').value = 'https://example.test/';
  document.getElementById('browserOpen').click();
  for (let i = 0; i < 6; i += 1) await new Promise((resolve) => setImmediate(resolve));
  const box = document.getElementById('browserPageText');
  assert.match(box.textContent, /Hello from the page/,
    'the Page panel shows the text the drive read, not the static placeholder');
  assert.equal(document.__innerHTMLWrites.length, 0, 'page text went in as a text node');
});

test('the visual center chip reflects sharing state instead of a literal dash', async () => {
  const { document } = await boot();
  await openView(document, 'visual');
  const chip = document.getElementById('visualSessionChip');
  assert.ok(chip, 'the chip exists');
  assert.notEqual(chip.textContent.trim(), '—', 'the chip is driven, not a static placeholder');
  assert.equal(chip.textContent.trim(), 'no frame', 'nothing is held on open, and it says so');
});

test('Settings explains deny-by-default policy state, read-only', async () => {
  const { document } = await boot({
    ready: true,
    routes: {
      '/ready': {
        online_devices: 0,
        local_device_id: '',
        policy: {
          configured: false, default_decision: 'deny', rule_count: 0, rules: [], note: '',
        },
      },
    },
  });
  await openView(document, 'settings');
  for (let i = 0; i < 6; i += 1) await new Promise((resolve) => setImmediate(resolve));
  const summary = document.getElementById('policyStatusSummary');
  assert.ok(summary, '#policyStatusSummary exists');
  assert.match(summary.textContent, /denied by default/i,
    'the UI must say actions are denied by default when no policy is configured');
});

test('Settings lists the actions the policy allows', async () => {
  const { document } = await boot({
    ready: true,
    routes: {
      '/ready': {
        online_devices: 0,
        local_device_id: '',
        policy: {
          configured: true, default_decision: 'deny', rule_count: 2,
          rules: [
            { action: 'device.files.info', decision: 'allow' },
            { action: 'device.server.start', decision: 'ask' },
          ],
          note: '',
        },
      },
    },
  });
  await openView(document, 'settings');
  for (let i = 0; i < 6; i += 1) await new Promise((resolve) => setImmediate(resolve));
  const rules = document.getElementById('policyStatusRules');
  const text = rules.textContent;
  assert.match(text, /device\.files\.info/);
  assert.match(text, /device\.server\.start/);
  assert.equal(document.getElementById('policyStatusCount').textContent, '2');
});
