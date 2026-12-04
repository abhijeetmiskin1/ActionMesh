'use strict';

const crypto = require('node:crypto');
const fs = require('node:fs');
const path = require('node:path');
const { execFileSync, spawnSync } = require('node:child_process');
const asar = require('@electron/asar');

//: The app tree that ships. Every `.py` under it is hashed and compared, not a
//: hand-picked subset: `voiceos/llm.py` -- the model planner -- was absent from a
//: curated list, so a rebuild that changed only the planner left the recorded source
//: fingerprint unchanged and verifyPackage never compared its bytes.
const APP_TREE = 'actionmesh';

//: The desktop sidecar lives at `desktop/app/sidecar.py` and is copied to the
//: runtime's `app/` root, so it is listed and verified on its own.
const SIDECAR = 'desktop/app/sidecar.py';

function walkPython(root, relative) {
  const found = [];
  const visit = (directory) => {
    for (const entry of fs.readdirSync(path.join(root, directory), { withFileTypes: true })) {
      if (entry.name === '__pycache__' || entry.name.startsWith('.')) continue;
      const child = `${directory}/${entry.name}`;
      if (entry.isDirectory()) visit(child);
      else if (entry.name.endsWith('.py')) found.push(child);
    }
  };
  if (fs.existsSync(path.join(root, relative))) visit(relative);
  return found.sort();
}

/** Every Python file that ships, repo-relative. Discovered, so it cannot drift. */
function pythonFiles(repoRoot) {
  return [...walkPython(repoRoot, APP_TREE), SIDECAR];
}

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

// Where a PYTHON_FILES entry lives inside the staged runtime, relative to the
// runtime root. The package tree mirrors the repo under app/; the sidecar is copied
// to app/ itself.
function stagedPythonPath(relative) {
  if (relative.startsWith('desktop/')) return relative.slice('desktop/'.length);
  return `app/${relative}`;
}

function bytesAt(root, relative) {
  return fs.readFileSync(path.join(root, ...relative.split('/')));
}

function sourceManifest(repoRoot, packageVersion, architecture = 'arm64') {
  const python = pythonFiles(repoRoot);
  const files = {};
  for (const relative of [...python, ...ELECTRON_FILES]) {
    // Python files are repo-relative; ELECTRON_FILES are relative to desktop/.
    const sourcePath = python.includes(relative) ? relative : `desktop/${relative}`;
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

// The Python sources the manifest records: the shipped app tree plus the sidecar.
function pythonEntries(manifest) {
  return Object.keys(manifest.files).filter(
    (relative) => relative.startsWith(`${APP_TREE}/`) || relative === SIDECAR,
  );
}

function verifyStaging(repoRoot, stagingRoot, manifest) {
  for (const relative of pythonEntries(manifest)) {
    const source = bytesAt(repoRoot, relative);
    const staged = bytesAt(stagingRoot, stagedPythonPath(relative));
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
  for (const relative of pythonEntries(manifest)) {
    const source = bytesAt(repoRoot, relative);
    const staged = bytesAt(runtimeRoot, stagedPythonPath(relative));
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
      ...Object.fromEntries(pythonEntries(manifest).map((relative) => [
        relative, sha256(bytesAt(runtimeRoot, stagedPythonPath(relative))),
      ])),
      ...Object.fromEntries(ELECTRON_FILES.map((relative) => [
        `desktop/${relative}`, sha256(asar.extractFile(archive, relative)),
      ])),
    },
  };
}

//: Every staged Python file must *parse* with the runtime that will execute it.
//: Hash comparison proves the bytes were copied; it says nothing about whether they
//: are Python. A `/** ... */` comment header once shipped this way and the packaged
//: app could not start its backend at all, while every hash in the manifest matched.
function verifyPythonParses(pythonBin, runtimeRoot) {
  const appRoot = path.join(runtimeRoot, 'app');
  const targets = [];
  const walk = (directory) => {
    for (const entry of fs.readdirSync(directory, { withFileTypes: true })) {
      const full = path.join(directory, entry.name);
      if (entry.isDirectory()) { if (entry.name !== '__pycache__') walk(full); }
      else if (entry.name.endsWith('.py')) targets.push(full);
    }
  };
  walk(appRoot);
  const result = spawnSync(pythonBin, ['-I', '-c', [
    'import os, py_compile, sys, tempfile',
    'bad = []',
    'with tempfile.TemporaryDirectory() as scratch:',
    '    for index, path in enumerate(sys.argv[1:]):',
    '        try:',
    '            py_compile.compile(path, cfile=os.path.join(scratch, f"{index}.pyc"), doraise=True)',
    '        except Exception as exc:',
    '            bad.append(f"{path}: {exc}")',
    'print("\\n".join(bad))',
    'sys.exit(1 if bad else 0)',
  ].join('\n'), ...targets], { encoding: 'utf8' });
  if (result.status !== 0) {
    throw new Error(`staged Python does not parse:\n${(result.stdout || result.stderr || '').trim()}`);
  }
}

module.exports = {
  APP_TREE, ELECTRON_FILES, SIDECAR, pythonFiles, sourceManifest, verifyStaging, verifyPackage,
  verifyPythonParses, stagedPythonPath,
};
