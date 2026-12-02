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

test('a backend serving another API contract is refused rather than retried', async (t) => {
  // Release numbers differ on purpose (shell 6.x, backend 0.x), so the contract is
  // what the shell pins. A backend advertising anything else must be refused up
  // front, not discovered route by route later.
  const server = http.createServer((_request, response) => {
    response.writeHead(200, { 'content-type': 'application/json' });
    response.end(JSON.stringify({
      status: 'ready', profile_id: 'expected-profile', profile_dir: '/tmp/expected-profile',
      api_contract: 99,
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
    (error) => error.code === 'API_CONTRACT_MISMATCH',
  );
});

test('a backend that omits the API contract is refused, not assumed compatible', async (t) => {
  const server = http.createServer((_request, response) => {
    response.writeHead(200, { 'content-type': 'application/json' });
    response.end(JSON.stringify({
      status: 'ready', profile_id: 'expected-profile', profile_dir: '/tmp/expected-profile',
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
    (error) => error.code === 'API_CONTRACT_MISMATCH',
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

test('the operator policy file is passed through to the backend, and only as a path', (t) => {
  const profile = fs.mkdtempSync(path.join(os.tmpdir(), 'actionmesh-policy-env-'));
  t.after(() => fs.rmSync(profile, { recursive: true, force: true }));
  const backend = new Backend({
    dataDir: profile,
    profileId: 'test-profile',
    appRoot: process.cwd(),
    isPackaged: false,
    resourcesPath: '',
    settings: { workspaceRoot: '', agentEnabled: false, policyFile: '/Users/me/policy.json' },
    key: 'test-only-key',
  });
  backend.prepare();
  const env = backend.env(12345, path.join(profile, 'workspace'));
  assert.equal(env.ACTIONMESH_POLICY_FILE, '/Users/me/policy.json',
    'a policy file path the operator chose must reach the backend');
});

test('with no policy file set, the backend gets no policy (fail-closed)', (t) => {
  const profile = fs.mkdtempSync(path.join(os.tmpdir(), 'actionmesh-nopolicy-env-'));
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
  assert.equal(env.ACTIONMESH_POLICY_FILE, undefined);
});
