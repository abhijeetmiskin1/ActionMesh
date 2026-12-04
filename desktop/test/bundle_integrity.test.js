'use strict';

const assert = require('node:assert/strict');
const fs = require('node:fs');
const os = require('node:os');
const path = require('node:path');
const test = require('node:test');
const asar = require('@electron/asar');
const integrity = require('../scripts/bundle_integrity');

const desktopRoot = path.resolve(__dirname, '..');
const repoRoot = path.resolve(desktopRoot, '..');

function copyRelative(sourceRoot, targetRoot, sourceRelative, targetRelative = sourceRelative) {
  const source = path.join(sourceRoot, ...sourceRelative.split('/'));
  const target = path.join(targetRoot, ...targetRelative.split('/'));
  fs.mkdirSync(path.dirname(target), { recursive: true });
  fs.copyFileSync(source, target);
}

test('bundle integrity gate accepts matching staging and packaged sources', async (t) => {
  const scratch = fs.mkdtempSync(path.join(os.tmpdir(), 'actionmesh-bundle-integrity-'));
  t.after(() => fs.rmSync(scratch, { recursive: true, force: true }));
  const staging = path.join(scratch, 'runtime');
  const appSource = path.join(scratch, 'app-source');
  const app = path.join(scratch, 'ActionMesh.app');
  const resources = path.join(app, 'Contents', 'Resources');
  for (const relative of integrity.pythonFiles(repoRoot)) {
    copyRelative(repoRoot, staging, relative, integrity.stagedPythonPath(relative));
  }
  for (const relative of integrity.ELECTRON_FILES) copyRelative(desktopRoot, appSource, relative);

  const manifest = integrity.sourceManifest(repoRoot, 'test-version');
  integrity.verifyStaging(repoRoot, staging, manifest);
  fs.mkdirSync(path.join(resources, 'runtime'), { recursive: true });
  for (const relative of integrity.pythonFiles(repoRoot)) {
    copyRelative(staging, path.join(resources, 'runtime'), integrity.stagedPythonPath(relative));
  }
  fs.writeFileSync(
    path.join(resources, 'runtime', 'build-manifest.json'),
    JSON.stringify(manifest),
  );
  await asar.createPackage(appSource, path.join(resources, 'app.asar'));

  assert.equal(
    integrity.verifyPackage(repoRoot, app, staging, manifest).source_fingerprint,
    manifest.source_fingerprint,
  );
});

test('bundle integrity gate rejects stale staged backend modules', () => {
  const scratch = fs.mkdtempSync(path.join(os.tmpdir(), 'actionmesh-stale-runtime-'));
  try {
    for (const relative of integrity.pythonFiles(repoRoot)) {
      copyRelative(repoRoot, scratch, relative, `app/${relative}`);
    }
    fs.appendFileSync(path.join(scratch, 'app', 'actionmesh', 'api.py'), '\n# stale\n');
    assert.throws(
      () => integrity.verifyStaging(repoRoot, scratch, integrity.sourceManifest(repoRoot, 'v')),
      /stale staged runtime source: actionmesh\/api\.py/,
    );
  } finally {
    fs.rmSync(scratch, { recursive: true, force: true });
  }
});
