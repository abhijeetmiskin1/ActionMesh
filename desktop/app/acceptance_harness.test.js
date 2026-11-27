'use strict';

const assert = require('node:assert/strict');
const { EventEmitter } = require('node:events');
const fs = require('node:fs');
const os = require('node:os');
const path = require('node:path');
const test = require('node:test');
const { resolveProfile } = require('./profile');
const {
  findOwnedBackendPid, launchVerifiedInstance, normalProfilePath,
  validateHydratedRecords, validateRuntimeIdentity,
} = require('./acceptance_harness');
const packageVersion = require('../package.json').version;

function writeBundleInfo(bundle) {
  fs.mkdirSync(path.join(bundle, 'Contents'), { recursive: true });
  fs.writeFileSync(path.join(bundle, 'Contents', 'Info.plist'), `<?xml version="1.0" encoding="UTF-8"?>
<!DOCTYPE plist PUBLIC "-//Apple//DTD PLIST 1.0//EN" "http://www.apple.com/DTDs/PropertyList-1.0.dtd">
<plist version="1.0"><dict>
<key>CFBundleIdentifier</key><string>com.actionmesh.voiceos</string>
<key>CFBundleShortVersionString</key><string>${packageVersion}</string>
</dict></plist>`);
}

function identityFor(expected) {
  return {
    acceptance_session_id: expected.sessionId,
    app_id: expected.appId,
    app_version: expected.appVersion,
    executable_path: expected.executablePath,
    electron_pid: expected.electronPid,
    packaged: true,
    profile_id: expected.profileId,
    profile_path: expected.profilePath,
    database_dir: path.join(expected.profilePath, 'db'),
    backend_status: 'ready',
    backend_pid: 4322,
    backend_parent_pid: expected.electronPid,
    backend_profile_id: expected.profileId,
    backend_profile_path: expected.profilePath,
    backend_data_dir: expected.profilePath,
    backend_executable_path: expected.backendExecutablePath,
    backend_launch_path: expected.backendLaunchPath,
    authenticated_backend_status: 'ready',
    authenticated_backend_profile_id: expected.profileId,
    authenticated_backend_profile_path: expected.profilePath,
    backend_port: 43123,
    ui_readiness: {
      app_initialized: { ready: true },
      projects_loaded: { ready: true, project_ids: [], goal_ids: [] },
      goal_history_loaded: { ready: true, event_ids: [] },
    },
  };
}

test('cleanup selects only the expected bundled backend directly owned by Electron', () => {
  const expected = '/tmp/ActionMesh.app/Contents/Resources/runtime/python/bin/python3';
  const rows = [
    '900 100 /tmp/ActionMesh.app/Contents/MacOS/ActionMesh',
    `901 900 ${expected} -m uvicorn actionmesh.api:app --host 127.0.0.1 --port 1234`,
    '902 900 /usr/bin/python3 -m uvicorn actionmesh.api:app --host 127.0.0.1 --port 1235',
    `903 1 ${expected} -m uvicorn actionmesh.api:app --host 127.0.0.1 --port 1236`,
  ].join('\n');
  assert.equal(findOwnedBackendPid(rows, 900, expected), 901);
  assert.equal(findOwnedBackendPid(rows, 999, expected), null);
});

test('acceptance identity requires the exact packaged process, profile and authenticated backend', () => {
  const expected = {
    sessionId: '01234567-89ab-cdef-0123-456789abcdef',
    appId: 'com.actionmesh.voiceos',
    appVersion: packageVersion,
    electronPid: 4321,
    executablePath: '/tmp/app/Contents/MacOS/ActionMesh',
    backendExecutablePath: '/tmp/app/Contents/Resources/runtime/python/bin/python3',
    backendLaunchPath: '/tmp/app/Contents/Resources/runtime/python/bin/python3',
    profileId: 'profile-identity',
    profilePath: '/tmp/profile-identity',
  };
  const identity = identityFor(expected);
  assert.equal(validateRuntimeIdentity(identity, expected), identity);
  assert.throws(() => validateRuntimeIdentity({
    ...identity, ui_readiness: { app_initialized: { ready: true } },
  }, expected), /renderer, project store, or goal history/);
  for (const [field, value] of [
    ['executable_path', '/Applications/ActionMesh.app/Contents/MacOS/ActionMesh'],
    ['profile_id', 'normal-profile'],
    ['backend_profile_id', 'normal-profile'],
    ['authenticated_backend_profile_path', '/Users/other/Application Support/ActionMesh'],
    ['electron_pid', 1],
    ['packaged', false],
  ]) {
    assert.throws(() => validateRuntimeIdentity({ ...identity, [field]: value }, expected));
  }
});

test('acceptance checks hydrated project, goal and non-empty stored event IDs', () => {
  const identity = identityFor({
    sessionId: '01234567-89ab-cdef-0123-456789abcdef', appId: 'com.actionmesh.voiceos',
    appVersion: packageVersion, electronPid: 4321,
    executablePath: '/tmp/app/Contents/MacOS/ActionMesh',
    backendExecutablePath: '/tmp/app/Contents/Resources/runtime/python/bin/python3',
    backendLaunchPath: '/tmp/app/Contents/Resources/runtime/python/bin/python3',
    profileId: 'profile-identity', profilePath: '/tmp/profile-identity',
  });
  identity.ui_readiness.projects_loaded.project_ids = ['a'.repeat(32)];
  identity.ui_readiness.projects_loaded.goal_ids = ['b'.repeat(32)];
  identity.ui_readiness.goal_history_loaded.goal_id = 'b'.repeat(32);
  identity.ui_readiness.goal_history_loaded.event_ids = [1];
  assert.equal(validateHydratedRecords(identity, { projectId: 'a'.repeat(32), goalId: 'b'.repeat(32) }), true);
  assert.throws(() => validateHydratedRecords(identity, { projectId: 'c'.repeat(32) }), /expected project/);
  identity.ui_readiness.goal_history_loaded.event_ids = [];
  assert.throws(() => validateHydratedRecords(identity, { goalId: 'b'.repeat(32) }), /event history/);
});

test('harness refuses normal-profile and non-temporary launches before spawning', async () => {
  let spawned = false;
  const spawnProcess = () => { spawned = true; throw new Error('must not spawn'); };
  const home = os.homedir();
  const normal = normalProfilePath({ platform: process.platform, home, env: process.env });
  const root = fs.mkdtempSync(path.join(os.tmpdir(), 'actionmesh-acceptance-refusal-'));
  const fakeBundle = path.join(root, 'ActionMesh.app');
  const executable = path.join(fakeBundle, 'Contents', 'MacOS', 'ActionMesh');
  const backendExecutable = path.join(fakeBundle, 'Contents', 'Resources', 'runtime', 'python', 'bin', 'python3');
  writeBundleInfo(fakeBundle);
  fs.mkdirSync(path.dirname(executable), { recursive: true });
  fs.writeFileSync(executable, 'packaged executable', { mode: 0o755 });
  fs.mkdirSync(path.dirname(backendExecutable), { recursive: true });
  fs.writeFileSync(backendExecutable, 'bundled backend', { mode: 0o755 });
  assert.equal(typeof normal, 'string');
  await assert.rejects(
    launchVerifiedInstance({ appBundlePath: fakeBundle, profilePath: normal, spawnProcess }),
    /normal Application Support profile/,
  );
  const outsideTmp = path.join(home, 'Library', 'Application Support', 'acceptance-profile');
  await assert.rejects(
    launchVerifiedInstance({ appBundlePath: fakeBundle, profilePath: outsideTmp, spawnProcess }),
    /temporary directory/,
  );
  assert.equal(spawned, false);
  fs.rmSync(root, { recursive: true, force: true });
});

test('launch targets the exact executable and requires its fresh backend identity nonce', async (t) => {
  const root = fs.mkdtempSync(path.join(os.tmpdir(), 'actionmesh-acceptance-'));
  t.after(() => fs.rmSync(root, { recursive: true, force: true }));
  const bundle = path.join(root, 'Build.app');
  const executable = path.join(bundle, 'Contents', 'MacOS', 'ActionMesh');
  const profilePath = path.join(root, 'profile');
  fs.mkdirSync(path.dirname(executable), { recursive: true });
  writeBundleInfo(bundle);
  fs.writeFileSync(executable, '#!/bin/sh\nexit 0\n', { mode: 0o755 });
  const backendExecutable = path.join(bundle, 'Contents', 'Resources', 'runtime', 'python', 'bin', 'python3');
  fs.mkdirSync(path.dirname(backendExecutable), { recursive: true });
  fs.writeFileSync(backendExecutable, 'bundled backend', { mode: 0o755 });
  let child;
  let argsSeen;
  const spawnProcess = (executableArg, args) => {
    assert.equal(executableArg, fs.realpathSync(executable));
    argsSeen = args;
    child = new EventEmitter();
    child.pid = 4321;
    child.exitCode = null;
    child.kill = () => {
      child.exitCode = 0;
      process.nextTick(() => child.emit('exit', 0, null));
      return true;
    };
    const selectedProfile = resolveProfile(args, { env: {} });
    const session = args.find((arg) => arg.startsWith('--actionmesh-acceptance-id=')).split('=')[1];
    const expected = {
      sessionId: session,
      appId: 'com.actionmesh.voiceos',
      appVersion: packageVersion,
      electronPid: child.pid,
      executablePath: fs.realpathSync(executable),
      backendExecutablePath: fs.realpathSync(backendExecutable),
      backendLaunchPath: path.join(fs.realpathSync(bundle), 'Contents', 'Resources', 'runtime', 'python', 'bin', 'python3'),
      profileId: selectedProfile.id,
      profilePath: selectedProfile.path,
    };
    fs.writeFileSync(path.join(profilePath, 'runtime-identity.json'), JSON.stringify(identityFor(expected)));
    return child;
  };
  const launched = await launchVerifiedInstance({
    appBundlePath: bundle,
    profilePath,
    spawnProcess,
    inspectProcess: () => true,
    timeoutMs: 500,
  });
  assert.ok(argsSeen.includes('--actionmesh-profile'));
  assert.ok(argsSeen.includes(fs.realpathSync(profilePath)));
  assert.ok(argsSeen.some((arg) => arg.startsWith('--actionmesh-acceptance-id=')));
  assert.equal(launched.identity.profile_path, fs.realpathSync(profilePath));
  await launched.close();
  assert.equal(child.exitCode, 0);
});
