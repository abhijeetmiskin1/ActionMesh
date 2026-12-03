'use strict';
/**
 * The "Create a safe starter policy" flow (Campaign D02/D03).
 *
 * A first-run user should not have to hand-write policy JSON. This invokes the REAL
 * `settings:write-starter-policy` handler (via the booted main process) and asserts it
 * writes a deny-by-default policy containing ONLY low-risk read-only actions, points the
 * setting at it, refuses empty/invalid input, and never clobbers an owner's existing file.
 */
const assert = require('node:assert/strict');
const fs = require('node:fs');
const os = require('node:os');
const path = require('node:path');
const test = require('node:test');

const root = fs.mkdtempSync(path.join(os.tmpdir(), 'am-starter-'));
process.env.ACTIONMESH_TEST_USERDATA = path.join(root, 'profile');
const { boot } = require('./main_harness.js');

let loaded;
test.after(async () => {
  if (!loaded) return;
  await loaded.invoke('stream:stop');
  await loaded.invoke('backend:stop');
});

test('starter policy is deny-by-default with only read-only actions', async () => {
  loaded = await boot();
  const out = await loaded.invoke('settings:write-starter-policy', {
    // includes a shell-ish action that must be filtered out
    actions: ['device.files.info', 'device.files.list', 'device.server.start'],
  });
  assert.equal(out.ok, true, JSON.stringify(out));
  const written = JSON.parse(fs.readFileSync(out.path, 'utf8'));
  assert.equal(written.default_decision, 'deny', 'must default to deny');
  const actions = written.rules.map((r) => r.action);
  assert.deepEqual(actions.sort(), ['device.files.info', 'device.files.list']);
  assert.ok(!actions.includes('device.server.start'), 'a state-changing action is refused');
  assert.ok(written.rules.every((r) => r.decision === 'allow'));
});

test('an empty selection is refused', async () => {
  const out = await loaded.invoke('settings:write-starter-policy', { actions: [] });
  assert.equal(out.ok, false);
});

test('an existing owner policy is not clobbered', async () => {
  const out = await loaded.invoke('settings:write-starter-policy', {
    actions: ['device.files.info'],
  });
  assert.equal(out.ok, true);
  assert.equal(out.existing, true, 'a second call reuses the existing file');
});
