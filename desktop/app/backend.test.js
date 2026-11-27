'use strict';

const assert = require('node:assert/strict');
const http = require('node:http');
const fs = require('node:fs');
const os = require('node:os');
const path = require('node:path');
const test = require('node:test');
const { Backend } = require('./backend');

test('backend disables Python bytecode writes for sealed packaged resources', (t) => {
  const profile = fs.mkdtempSync(path.join(os.tmpdir(), 'actionmesh-backend-env-'));
  t.after(() => fs.rmSync(profile, { recursive: true, force: true }));
  const backend = new Backend({
    dataDir: profile,
    profileId: 'test-profile',
    appRoot: process.cwd(),
    isPackaged: false,
    resourcesPath: '',
    settings: { workspaceRoot: '', agentEnabled: false },
    key: 'test-only-key',
  });
  backend.prepare();
  const env = backend.env(12345, path.join(profile, 'workspace'));
  assert.equal(env.PYTHONDONTWRITEBYTECODE, '1');
});

test('backend identity mismatch fails immediately instead of being retried as not-ready', async (t) => {
  const server = http.createServer((_request, response) => {
    response.writeHead(200, { 'content-type': 'application/json' });
    response.end(JSON.stringify({
      status: 'ready', profile_id: 'other-profile', profile_dir: '/tmp/other-profile',
    }));
  });
  await new Promise((resolve) => server.listen(0, '127.0.0.1', resolve));
  t.after(() => {
    server.closeAllConnections();
    return new Promise((resolve) => server.close(resolve));
  });
  const backend = Object.create(Backend.prototype);
  backend.baseUrl = `http://127.0.0.1:${server.address().port}`;
  backend.key = 'test-only-key';
  backend.profileId = 'expected-profile';
  backend.dataDir = '/tmp/expected-profile';
  backend.child = { pid: 1 };

  await assert.rejects(
    backend.waitReady(10_000),
    (error) => error.code === 'PROFILE_IDENTITY_MISMATCH',
  );
});

test('backend readiness timeout reports the last HTTP failure without response content', async (t) => {
  const server = http.createServer((_request, response) => {
    response.writeHead(401, { 'content-type': 'application/json' });
    response.end(JSON.stringify({ detail: 'unauthorized' }));
  });
  await new Promise((resolve) => server.listen(0, '127.0.0.1', resolve));
  t.after(() => {
    server.closeAllConnections();
    return new Promise((resolve) => server.close(resolve));
  });
  const backend = Object.create(Backend.prototype);
  backend.baseUrl = `http://127.0.0.1:${server.address().port}`;
  backend.key = 'test-only-key';
  backend.profileId = 'expected-profile';
  backend.dataDir = '/tmp/expected-profile';
  backend.child = { pid: 1 };

  await assert.rejects(
    backend.waitReady(350),
    /last check: readiness endpoint returned HTTP 401/,
  );
});
