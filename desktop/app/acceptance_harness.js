'use strict';

const crypto = require('node:crypto');
const fs = require('node:fs');
const os = require('node:os');
const path = require('node:path');
const { execFileSync } = require('node:child_process');
const { spawn } = require('node:child_process');
const { resolveProfile } = require('./profile');
const expectedVersion = require('../package.json').version;

function canonicalExistingPath(value, label) {
  if (typeof value !== 'string' || !path.isAbsolute(value)) {
    throw new Error(`${label} must be an absolute path`);
  }
  const resolved = path.resolve(value);
  let ancestor = resolved;
  while (!fs.existsSync(ancestor) && path.dirname(ancestor) !== ancestor) ancestor = path.dirname(ancestor);
  if (!fs.statSync(ancestor).isDirectory()) throw new Error(`${label} must be inside a directory`);
  return path.resolve(fs.realpathSync(ancestor), path.relative(ancestor, resolved));
}

function normalProfilePath({ platform = process.platform, home = os.homedir(), env = process.env } = {}) {
  return platform === 'darwin'
    ? path.join(home, 'Library', 'Application Support', 'ActionMesh')
    : path.join(env.XDG_CONFIG_HOME || path.join(home, '.config'), 'ActionMesh');
}

function bundleValue(bundle, key) {
  return execFileSync('/usr/libexec/PlistBuddy', [
    '-c', `Print :${key}`, path.join(bundle, 'Contents', 'Info.plist'),
  ], { encoding: 'utf8' }).trim();
}

function validateRuntimeIdentity(identity, expected) {
  if (!identity || typeof identity !== 'object') throw new Error('runtime identity is missing');
  const checks = [
    ['acceptance_session_id', expected.sessionId],
    ['app_id', expected.appId],
    ['app_version', expected.appVersion],
    ['electron_pid', expected.electronPid],
    ['executable_path', expected.executablePath],
    ['profile_id', expected.profileId],
    ['profile_path', expected.profilePath],
    ['backend_profile_id', expected.profileId],
    ['backend_profile_path', expected.profilePath],
    ['backend_data_dir', expected.profilePath],
    ['backend_executable_path', expected.backendExecutablePath],
    ['backend_launch_path', expected.backendLaunchPath],
    ['database_dir', path.join(expected.profilePath, 'db')],
    ['backend_parent_pid', expected.electronPid],
    ['backend_status', 'ready'],
  ];
  for (const [field, value] of checks) {
    if (identity[field] !== value) throw new Error(`runtime identity mismatch: ${field}`);
  }
  if (!Number.isInteger(identity.backend_pid) || identity.backend_pid <= 0) {
    throw new Error('runtime identity mismatch: backend_pid');
  }
  if (identity.authenticated_backend_status !== 'ready'
      || identity.authenticated_backend_profile_id !== expected.profileId
      || identity.authenticated_backend_profile_path !== expected.profilePath) {
    throw new Error('authenticated backend identity mismatch');
  }
  if (identity.packaged !== true) throw new Error('acceptance target is not a packaged application');
  if (!identity.ui_readiness?.app_initialized?.ready
      || !identity.ui_readiness?.projects_loaded?.ready
      || !identity.ui_readiness?.goal_history_loaded?.ready) {
    throw new Error('renderer, project store, or goal history has not finished loading');
  }
  return identity;
}

function validateHydratedRecords(identity, { projectId = '', goalId = '' } = {}) {
  const ui = identity && identity.ui_readiness;
  if (!ui?.projects_loaded?.ready || !ui?.goal_history_loaded?.ready) {
    throw new Error('project or goal history has not finished loading');
  }
  if (projectId && !ui.projects_loaded.project_ids?.includes(projectId)) {
    throw new Error('expected project is not present in the hydrated Projects view');
  }
  if (goalId && (!ui.projects_loaded.goal_ids?.includes(goalId)
      || ui.goal_history_loaded.goal_id !== goalId
      || !Array.isArray(ui.goal_history_loaded.event_ids)
      || ui.goal_history_loaded.event_ids.length < 1)) {
    throw new Error('expected goal or its event history is not present in the hydrated Projects view');
  }
  return true;
}

function inspectOwnedProcess(pid, expectedCommand, expectedParentPid) {
  try {
    const command = execFileSync('/bin/ps', ['-p', String(pid), '-o', 'command='], { encoding: 'utf8' }).trim();
    const parent = Number(execFileSync('/bin/ps', ['-p', String(pid), '-o', 'ppid='], { encoding: 'utf8' }).trim());
    const commandMatches = command.startsWith(`${expectedCommand} `) || command === expectedCommand;
    return {
      matches: commandMatches && (expectedParentPid === undefined || parent === expectedParentPid),
      command,
      parentPid: parent,
    };
  } catch {
    return { matches: false, command: '', parentPid: null };
  }
}

function findOwnedBackendPid(rows, parentPid, backendExecutablePath) {
  for (const row of String(rows).split('\n')) {
    const match = row.trim().match(/^(\d+)\s+(\d+)\s+(.+)$/);
    if (!match || Number(match[2]) !== parentPid) continue;
    const command = match[3].trim();
    if (command.startsWith(`${backendExecutablePath} -m uvicorn actionmesh.api:app `)) {
      return Number(match[1]);
    }
  }
  return null;
}

function ownedBackendPid(parentPid, backendExecutablePath) {
  try {
    const rows = execFileSync('/bin/ps', ['-axo', 'pid=,ppid=,command='], { encoding: 'utf8' });
    return findOwnedBackendPid(rows, parentPid, backendExecutablePath);
  } catch { /* process listing unavailable; leave children untouched */ }
  return null;
}

function processMatches(pid, expectedCommand, expectedParentPid) {
  const observed = inspectOwnedProcess(pid, expectedCommand, expectedParentPid);
  return observed === true || Boolean(observed && observed.matches === true);
}

async function stopOwnedBackend(parentPid, backendExecutablePath) {
  const backendPid = ownedBackendPid(parentPid, backendExecutablePath);
  if (!backendPid) return;
  const signalIfStillOwned = (signal) => {
    const parent = Number(execFileSync('/bin/ps', [
      '-p', String(backendPid), '-o', 'ppid=',
    ], { encoding: 'utf8' }).trim());
    const backend = inspectOwnedProcess(backendPid, backendExecutablePath, parent);
    if (backend === true || (backend && backend.matches === true)) {
      process.kill(backendPid, signal);
      return true;
    }
    return false;
  };
  try { signalIfStillOwned('SIGTERM'); } catch { return; }
  await new Promise((resolve) => setTimeout(resolve, 1500));
  try { signalIfStillOwned('SIGKILL'); } catch { /* already exited */ }
}

async function launchVerifiedInstance({
  appBundlePath, profilePath, appId = 'com.actionmesh.voiceos', timeoutMs = 120_000,
  spawnProcess = spawn, appVersion = expectedVersion, inspectProcess = inspectOwnedProcess,
  expectedProjectId = '', expectedGoalId = '',
} = {}) {
  const bundle = canonicalExistingPath(appBundlePath, 'application bundle');
  if (!bundle.endsWith('.app') || !fs.statSync(bundle).isDirectory()) {
    throw new Error('acceptance target must be an explicit .app bundle');
  }
  if (bundleValue(bundle, 'CFBundleIdentifier') !== appId) {
    throw new Error('selected bundle identifier does not match the expected ActionMesh application');
  }
  const bundleVersion = bundleValue(bundle, 'CFBundleShortVersionString');
  if (bundleVersion !== appVersion) throw new Error('selected bundle version does not match the expected build');
  const executable = path.join(bundle, 'Contents', 'MacOS', 'ActionMesh');
  if (!fs.existsSync(executable) || !fs.statSync(executable).isFile()) {
    throw new Error('application executable is missing from the selected bundle');
  }
  const executablePath = fs.realpathSync(executable);
  const backendExecutablePath = fs.realpathSync(
    path.join(bundle, 'Contents', 'Resources', 'runtime', 'python', 'bin', 'python3'),
  );
  const backendLaunchPath = path.join(bundle, 'Contents', 'Resources', 'runtime', 'python', 'bin', 'python3');
  const requestedProfile = canonicalExistingPath(profilePath, 'acceptance profile');
  const normal = canonicalExistingPath(normalProfilePath(), 'normal profile');
  if (requestedProfile === normal) throw new Error('acceptance refuses the normal Application Support profile');
  const tempRoots = [...new Set([os.tmpdir(), '/tmp'].map((root) => canonicalExistingPath(root, 'temporary directory')))];
  const inTemporaryRoot = tempRoots.some((root) => {
    const relative = path.relative(root, requestedProfile);
    return Boolean(relative) && relative !== '..' && !relative.startsWith(`..${path.sep}`)
      && !path.isAbsolute(relative);
  });
  if (!inTemporaryRoot) {
    throw new Error('acceptance profile must be a child of the system temporary directory');
  }
  const profile = resolveProfile(['--actionmesh-profile', requestedProfile], { env: {} });
  const sessionId = crypto.randomUUID();
  const identityPath = path.join(profile.path, 'runtime-identity.json');
  const environment = {
    ...process.env,
    ACTIONMESH_PROFILE_DIR: profile.path,
    ACTIONMESH_ACCEPTANCE_ID: sessionId,
  };
  const child = spawnProcess(executablePath, [
    '--actionmesh-profile', profile.path,
    `--actionmesh-acceptance-id=${sessionId}`,
  ], { cwd: bundle, env: environment, stdio: 'ignore' });
  let exitInfo = null;
  child.once('exit', (code, signal) => { exitInfo = { code, signal }; });
  const expected = {
    sessionId,
    appId,
    appVersion,
    electronPid: child.pid,
    executablePath,
    backendExecutablePath,
    backendLaunchPath,
    profileId: profile.id,
    profilePath: profile.path,
  };
  const deadline = Date.now() + timeoutMs;
  let identity;
  let latestIdentity;
  try {
    while (Date.now() < deadline) {
      if (exitInfo) throw new Error(`selected application exited before identity verification (${exitInfo.signal || exitInfo.code})`);
      let current;
      try {
        current = JSON.parse(fs.readFileSync(identityPath, 'utf8'));
      } catch { /* wait for the main process's atomic identity publication */ }
      if (current && current.acceptance_session_id === sessionId) {
        latestIdentity = current;
        if (current.backend_status === 'failed') {
          throw new Error(`packaged backend startup failed: ${current.backend_error || 'no error detail recorded'}`);
        }
        const uiReady = current.ui_readiness?.app_initialized?.ready
          && current.ui_readiness?.projects_loaded?.ready
          && current.ui_readiness?.goal_history_loaded?.ready;
        if (current.backend_status !== 'ready' || !uiReady) {
          await new Promise((resolve) => setTimeout(resolve, 100));
          continue;
        }
        identity = validateRuntimeIdentity(current, expected);
        validateHydratedRecords(identity, { projectId: expectedProjectId, goalId: expectedGoalId });
        const electronProcess = inspectProcess(child.pid, executablePath, undefined);
        if (electronProcess !== true && (!electronProcess || electronProcess.matches !== true)) {
          throw new Error(`selected Electron executable process identity could not be confirmed: ${JSON.stringify(electronProcess)}`);
        }
        let launchPathMatches = false;
        try { launchPathMatches = fs.realpathSync(identity.backend_launch_path) === backendExecutablePath; }
        catch { /* invalid or missing launch path */ }
        const backendProcess = launchPathMatches
          ? inspectProcess(identity.backend_pid, identity.backend_launch_path, child.pid) : false;
        if (backendProcess !== true && (!backendProcess || backendProcess.matches !== true)) {
          throw new Error(`backend executable or process ownership mismatch: ${JSON.stringify(backendProcess)}`);
        }
        break;
      }
      await new Promise((resolve) => setTimeout(resolve, 100));
    }
    if (!identity) {
      const state = latestIdentity
        ? `; last backend state=${latestIdentity.backend_status || 'unknown'}${latestIdentity.backend_error ? `; ${latestIdentity.backend_error}` : ''}`
        : '; no runtime identity was published';
      throw new Error(`selected application did not publish a matching authenticated runtime identity${state}`);
    }
  } catch (error) {
    if (!exitInfo && child.pid) {
      try { child.kill('SIGTERM'); } catch { /* already exited */ }
      await Promise.race([
        new Promise((resolve) => child.once('exit', resolve)),
        new Promise((resolve) => setTimeout(resolve, 7_000)),
      ]);
      if (processMatches(child.pid, executablePath)) {
        try { child.kill('SIGKILL'); } catch { /* already exited */ }
        await stopOwnedBackend(child.pid, backendLaunchPath);
      }
    }
    throw error;
  }
  return {
    child,
    identity,
    async close() {
      if (exitInfo || child.exitCode !== null) return;
      child.kill('SIGTERM');
      await new Promise((resolve, reject) => {
        const timer = setTimeout(() => reject(new Error('owned app did not close after SIGTERM')), 8_000);
        child.once('exit', () => { clearTimeout(timer); resolve(); });
      });
    },
  };
}

module.exports = {
  findOwnedBackendPid,
  launchVerifiedInstance,
  normalProfilePath,
  ownedBackendPid,
  validateHydratedRecords,
  validateRuntimeIdentity,
};
