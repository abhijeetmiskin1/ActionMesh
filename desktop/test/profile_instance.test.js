'use strict';

const assert = require('node:assert/strict');
const fs = require('node:fs');
const os = require('node:os');
const path = require('node:path');
const test = require('node:test');
const { boot } = require('./main_harness.js');

const root = fs.mkdtempSync(path.join(os.tmpdir(), 'actionmesh-profile-instance-'));
process.env.ACTIONMESH_TEST_USERDATA = path.join(root, 'profile-a');

let booted;
test('the main process keeps the app-wide lock and refuses a different incoming profile', async () => {
  booted = await boot();
  const { store, stub } = booted;
  assert.equal(store.lockData.profileId.length, 24);
  assert.equal(store.userData, fs.realpathSync(path.join(root, 'profile-a')));
  const handler = store.appHandlers['second-instance'];
  assert.equal(typeof handler, 'function');
  handler({}, ['actionmesh', '--actionmesh-profile', path.join(root, 'profile-b')], process.cwd(), {
    profileId: 'different-profile-id',
  });
  assert.equal(store.dialogs.at(-1).title, 'ActionMesh profile already running');
  assert.match(store.dialogs.at(-1).content, /No profile data was opened/);
});

test.after(async () => {
  if (booted) {
    await booted.invoke('stream:stop');
    await booted.invoke('backend:stop');
  }
  fs.rmSync(root, { recursive: true, force: true });
});
