'use strict';

const crypto = require('node:crypto');
const fs = require('node:fs');
const path = require('node:path');
const { execFileSync } = require('node:child_process');
const asar = require('@electron/asar');

const PYTHON_FILES = [
  'actionmesh/api.py',
  'actionmesh/voiceos/project_goals.py',
  'actionmesh/core/executor/engine.py',
  'actionmesh/core/permissions/policy.py',
  'actionmesh/agent/definitions.py',
  'actionmesh/agent/provider.py',
  'actionmesh/agent/ides.py',
  'actionmesh/core/executor/serialization.py',
  'actionmesh/agent/parallelworld.py',
  'actionmesh/core/verification/engine.py',
  'actionmesh/agent/ides.py',
];

const ELECTRON_FILES = [
  'app/main.js',
  'app/preload.js',
  'app/backend.js',
  'app/acceptance_identity.js',
  'app/acceptance_harness.js',
  'app/profile.js',
  'app/ui_readiness.js',
  'app/task_output_store.js',
  'ui/app.js',
  'ui/index.html',
  'ui/styles.css',
];

function sha256(bytes) {
  return crypto.createHash('sha256').update(bytes).digest('hex');
}

function bytesAt(root, relative) {
  return fs.readFileSync(path.join(root, ...relative.split('/')));
}

function sourceManifest(repoRoot, packageVersion, architecture = 'arm64') {
  const files = {};
  for (const relative of [...PYTHON_FILES, ...ELECTRON_FILES]) {
    const sourcePath = relative.startsWith('actionmesh/')
      ? relative
      : `desktop/${relative}`;
    files[sourcePath] = sha256(bytesAt(repoRoot, sourcePath));
  }
  const sourceFingerprint = sha256(Buffer.from(
    Object.entries(files).sort(([a], [b]) => a.localeCompare(b))
      .map(([name, digest]) => `${name}\0${digest}`).join('\n'),
  ));
  let revision = 'unknown';
  try {
    revision = execFileSync('git', ['rev-parse', 'HEAD'], { cwd: repoRoot, encoding: 'utf8' }).trim();
  } catch { /* A source archive without Git still has a content fingerprint. */ }
  return {
    format: 1,
    package_version: packageVersion,
    architecture,
    source_revision: revision,
    source_fingerprint: sourceFingerprint,
    files,
    generated_at: new Date().toISOString(),
  };
}

function verifyStaging(repoRoot, stagingRoot, manifest) {
  for (const relative of PYTHON_FILES) {
    const source = bytesAt(repoRoot, relative);
    const staged = bytesAt(stagingRoot, `app/${relative}`);
    if (!source.equals(staged)) throw new Error(`stale staged runtime source: ${relative}`);
  }
  return manifest;
}

function verifyPackage(repoRoot, appPath, stagingRoot, manifest) {
  verifyStaging(repoRoot, stagingRoot, manifest);
  const resources = path.join(appPath, 'Contents', 'Resources');
  const packagedManifest = JSON.parse(fs.readFileSync(
    path.join(resources, 'runtime', 'build-manifest.json'), 'utf8',
  ));
  if (packagedManifest.source_fingerprint !== manifest.source_fingerprint) {
    throw new Error('packaged build manifest does not match the intended source fingerprint');
  }
  const runtimeRoot = path.join(resources, 'runtime');
  for (const relative of PYTHON_FILES) {
    const source = bytesAt(repoRoot, relative);
    const staged = bytesAt(runtimeRoot, `app/${relative}`);
    if (!source.equals(staged)) throw new Error(`packaged runtime differs from source: ${relative}`);
  }
  const archive = path.join(resources, 'app.asar');
  for (const relative of ELECTRON_FILES) {
    const packaged = asar.extractFile(archive, relative);
    const source = bytesAt(repoRoot, `desktop/${relative}`);
    if (!source.equals(packaged)) throw new Error(`packaged Electron asset differs from source: ${relative}`);
  }
  return {
    ...manifest,
    bundled_files: {
      ...Object.fromEntries(PYTHON_FILES.map((relative) => [
        relative, sha256(bytesAt(runtimeRoot, `app/${relative}`)),
      ])),
      ...Object.fromEntries(ELECTRON_FILES.map((relative) => [
        `desktop/${relative}`, sha256(asar.extractFile(archive, relative)),
      ])),
    },
  };
}

module.exports = { PYTHON_FILES, ELECTRON_FILES, sourceManifest, verifyStaging, verifyPackage };
