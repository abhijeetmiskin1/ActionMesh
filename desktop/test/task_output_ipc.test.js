'use strict';

const assert = require('node:assert/strict');
const fs = require('node:fs');
const os = require('node:os');
const path = require('node:path');
const test = require('node:test');
const { boot } = require('./main_harness.js');

const root = fs.mkdtempSync(path.join(os.tmpdir(), 'actionmesh-output-ipc-'));
process.env.ACTIONMESH_TEST_USERDATA = path.join(root, 'profile');
let booted;

test('main process redacts and encrypts requested output then restores it after backend loss', async () => {
  booted = await boot();
  const runId = 'a'.repeat(32);
  const route = `/api/v1/projects/${'b'.repeat(32)}/task-runs/${runId}/output`;
  const originalFetch = global.fetch;
  let body = { run_id:runId, execution_id:'exec-a', status:'AVAILABLE_TRANSIENT',
    stdout:'API_KEY=sk-12345678901234567890\nnormal', stderr:'', digest:'sha256', truncated:false };
  global.fetch = async () => ({ ok:true, status:200, text:async () => JSON.stringify(body) });
  try {
    const captured = await booted.invoke('api:request', { method:'GET', path:route });
    assert.equal(captured.body.persisted, true);
    assert.match(captured.body.stdout, /API_KEY=\[REDACTED\]/);
    assert.doesNotMatch(captured.body.stdout, /sk-12345678901234567890/);

    body = { run_id:runId, execution_id:'exec-a', status:'UNAVAILABLE_AFTER_RESTART_OR_RETENTION' };
    const restored = await booted.invoke('api:request', { method:'GET', path:route });
    assert.equal(restored.body.status, 'AVAILABLE_PERSISTED');
    assert.match(restored.body.stdout, /API_KEY=\[REDACTED\]/);
  } finally {
    global.fetch = originalFetch;
  }
});

test.after(async () => {
  if (booted) {
    await booted.invoke('stream:stop');
    await booted.invoke('backend:stop');
  }
  fs.rmSync(root, { recursive:true, force:true });
});
