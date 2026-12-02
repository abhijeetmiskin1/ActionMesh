'use strict';
/**
 * Desktop appearance: Light / Dark / System.
 *
 * The renderer chooses the palette by setting `data-theme` on the document element;
 * the palette itself is CSS tokens. These tests boot the real `ui/app.js` against the
 * fake document and assert the three things a person relies on: the control exists and
 * is wired, picking Dark actually changes the active theme, and Light stays the
 * default on a profile that never chose one. The CSS assertions prove the dark token
 * block is real and gated, not a documented intention.
 *
 * Nothing here lays out; every assertion is about an attribute the page set or a
 * listener it attached.
 */
const assert = require('node:assert/strict');
const fs = require('node:fs');
const path = require('node:path');
const test = require('node:test');

const { install } = require('./dom_harness.js');

const UI = path.join(__dirname, '..', 'ui');
const css = fs.readFileSync(path.join(UI, 'styles.css'), 'utf8');

/** A minimal bridge: state carries an `appearance`; updateSettings records the patch. */
function bridgeWith({ appearance } = {}) {
  const settings = {
    appearance,
    shortcut: 'CommandOrControl+Shift+Space', shortcutEnabled: true, notificationsEnabled: false,
    agentEnabled: false, deviceName: 'This laptop', workspaceRoot: '/workspace',
    allowShell: false, allowDesktop: false, allowBrowser: false,
    allowGithubRead: false, allowDriveRead: false, allowMedia: false, allowedCommands: [],
  };
  const state = () => ({
    version: '1.0.0', appId: 'com.actionmesh.desktop', electron: '45', chrome: '120',
    platform: 'linux', arch: 'x64', packaged: false,
    backend: { status: 'ready', port: 1234 },
    settings, purposes: {}, provider: null, shortcutRegistered: true,
  });
  const calls = [];
  const noop = async () => ({ ok: true });
  return {
    calls,
    state: async () => state(),
    updateSettings: async (patch) => { calls.push({ name: 'updateSettings', patch }); return { ok: true, settings, shortcut: { registered: true } }; },
    purposeSpecs: async (purpose) => ({ ok: true, purpose, specs: [] }),
    purposeStatus: async (purpose) => ({ ok: true, status: { purpose, state: 'not_configured' } }),
    purposeConfigure: noop, purposeRemove: noop, purposeTest: noop, purposeSetModel: noop,
    purposeSetDefault: noop, request: async () => ({ ok: false, status: 0, error: 'offline' }),
    startStream: noop, stopStream: noop, startBackend: noop, stopBackend: noop, restartBackend: noop,
    backendLogs: async () => ({ ok: true, lines: [] }), openDataDir: noop, showAbout: noop,
    openWebPage: noop, clearWebSession: noop, openExternal: noop,
    onStreamEvent: () => () => {}, onStreamStatus: () => () => {},
    onBackendChanged: () => () => {}, onNavigate: () => () => {},
  };
}

async function boot(opts) {
  const bridge = bridgeWith(opts);
  const page = install({ bridge });
  const app = page.load();
  await app.boot();
  return { ...page, bridge, app };
}

/** Show the Settings view and let refreshSettings settle (it repaints the controls). */
async function openSettings(document) {
  document.querySelector('.nav-item[data-view="settings"]').click();
  for (let i = 0; i < 6; i += 1) await new Promise((resolve) => setImmediate(resolve));
}

test('the appearance control exists, is labelled, and is wired', async () => {
  const { document } = await boot({ appearance: 'light' });
  const select = document.getElementById('setAppearance');
  assert.ok(select, '#setAppearance exists in Settings');
  // A native <select> inside a <label> gets its accessible name from the label text,
  // so a screen reader announces "Appearance". The harness tokeniser builds elements
  // but not text nodes, so the visible label text is asserted against the source.
  const label = select.parentNode;
  assert.equal(label.tagName, 'LABEL', 'the control sits inside its <label>');
  const html = fs.readFileSync(path.join(UI, 'index.html'), 'utf8');
  assert.match(html, /<label class="field appearance-field">Appearance[\s\S]*?id="setAppearance"/,
    'the label names it "Appearance" in the markup');
  assert.ok(Object.keys(select.listeners || {}).length > 0, 'the select has a change listener');
});

test('picking Dark sets data-theme="dark" on the document element', async () => {
  const { document } = await boot({ appearance: 'light' });
  assert.equal(document.documentElement.getAttribute('data-theme'), null,
    'light is the default and leaves data-theme unset');
  const select = document.getElementById('setAppearance');
  select.value = 'dark';
  select.dispatch('change', { target: select });
  assert.equal(document.documentElement.getAttribute('data-theme'), 'dark',
    'choosing Dark applies the dark token set immediately');
});

test('picking System sets data-theme="system" so CSS can follow the OS', async () => {
  const { document } = await boot({ appearance: 'light' });
  const select = document.getElementById('setAppearance');
  select.value = 'system';
  select.dispatch('change', { target: select });
  assert.equal(document.documentElement.getAttribute('data-theme'), 'system');
});

test('a saved Dark appearance is applied on boot, not only after a click', async () => {
  const { document } = await boot({ appearance: 'dark' });
  assert.equal(document.documentElement.getAttribute('data-theme'), 'dark',
    'the persisted choice survives a restart through the settings store');
  await openSettings(document);
  assert.equal(document.getElementById('setAppearance').value, 'dark',
    'the control reflects the saved value');
});

test('light stays the default on a profile that never chose an appearance', async () => {
  const { document } = await boot({ appearance: undefined });
  assert.equal(document.documentElement.getAttribute('data-theme'), null,
    'an absent setting paints the light :root palette, not an unstyled page');
  await openSettings(document);
  assert.equal(document.getElementById('setAppearance').value, 'light');
});

test('the saved appearance is written through the existing settings store', async () => {
  const { document, bridge } = await boot({ appearance: 'light' });
  const select = document.getElementById('setAppearance');
  select.value = 'dark';
  select.dispatch('change', { target: select });
  document.getElementById('settingsSave').click();
  for (let i = 0; i < 6; i += 1) await new Promise((resolve) => setImmediate(resolve));
  const saved = bridge.calls.find((call) => call.name === 'updateSettings');
  assert.ok(saved, 'Save called updateSettings');
  assert.equal(saved.patch.appearance, 'dark', 'the known-good value is persisted');
});

// ---------------------------------------------------------------------------
// The palette itself is real and gated — not just a listener that does nothing.
// ---------------------------------------------------------------------------

test('the dark block overrides the token set (surfaces, text, borders, accents, status)', () => {
  const dark = css.match(/\[data-theme="dark"\]\s*\{([\s\S]*?)\}/);
  assert.ok(dark, 'a [data-theme="dark"] token block exists');
  const body = dark[1];
  for (const token of ['--bg', '--surface', '--ink', '--line', '--green', '--ok', '--warn', '--bad']) {
    assert.match(body, new RegExp(`${token}:`), `dark overrides ${token}`);
  }
  // The dark background is genuinely dark, not the light one under a new name.
  assert.match(body, /--bg:\s*#0F1412/);
});

test('light is the default: the :root block is unchanged and dark is opt-in', () => {
  const root = css.match(/:root\s*\{([\s\S]*?)\}/);
  assert.ok(root, 'the :root token block exists');
  assert.match(root[1], /--bg:\s*#F7F9F5/);
  assert.match(root[1], /--surface:\s*#FFFFFF/);
  // The dark background colour is defined only inside a gated selector; the default
  // :root block never carries it, so an unset theme cannot render dark by accident.
  assert.equal(/--bg:\s*#0F1412/.test(root[1]), false,
    'the default :root does not carry the dark surface');
});
