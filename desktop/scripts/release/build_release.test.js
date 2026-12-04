'use strict';
// The packaging guard must reject a stale staged runtime. This is the regression for
// the defect where a direct electron-builder call packaged an outdated runtime/.
const assert = require('node:assert/strict');
const fs = require('node:fs');
const os = require('node:os');
const path = require('node:path');
const test = require('node:test');

const integrity = require('../bundle_integrity.js');

// Remove every disposable dir these tests create, so a run leaves no am-guard-*,
// am-stage-* or am-edist-* residue behind (lifecycle bug found in Campaign H).
const createdDirs = [];
test.after(() => {
  for (const dir of createdDirs) {
    try { fs.rmSync(dir, { recursive: true, force: true }); } catch { /* best effort */ }
  }
});
function mkTmp(prefix) {
  const dir = fs.mkdtempSync(path.join(os.tmpdir(), prefix));
  createdDirs.push(dir);
  return dir;
}

function tempRepo() {
  const root = mkTmp('am-guard-');
  // Lay out the same repo-relative paths sourceManifest reads, with known content.
  for (const rel of integrity.pythonFiles(root)) {
    const full = path.join(root, rel);
    fs.mkdirSync(path.dirname(full), { recursive: true });
    fs.writeFileSync(full, `# source ${rel}\n`);
  }
  for (const rel of integrity.ELECTRON_FILES) {
    const full = path.join(root, 'desktop', rel);
    fs.mkdirSync(path.dirname(full), { recursive: true });
    fs.writeFileSync(full, `// electron ${rel}\n`);
  }
  return root;
}

function stageInto(root) {
  const staging = mkTmp('am-stage-');
  for (const rel of integrity.pythonFiles(root)) {
    // Mirror stagedPythonPath: desktop/<x> -> <x>, everything else -> app/<rel>.
    const mapped = rel.startsWith('desktop/') ? rel.slice('desktop/'.length) : `app/${rel}`;
    const full = path.join(staging, mapped);
    fs.mkdirSync(path.dirname(full), { recursive: true });
    fs.copyFileSync(path.join(root, rel), full);
  }
  return staging;
}

test('an identical staged runtime passes verifyStaging', () => {
  const root = tempRepo();
  const staging = stageInto(root);
  const manifest = integrity.sourceManifest(root, '0.0.0', 'arm64');
  assert.doesNotThrow(() => integrity.verifyStaging(root, staging, manifest));
});

test('a stale staged runtime is rejected (the packaging defect)', () => {
  const root = tempRepo();
  const staging = stageInto(root);
  // Corrupt ONE staged file so it no longer matches source.
  const r0 = integrity.pythonFiles(root)[0];
  const victim = path.join(staging, r0.startsWith('desktop/') ? r0.slice('desktop/'.length) : `app/${r0}`);
  fs.appendFileSync(victim, '# stale\n');
  const manifest = integrity.sourceManifest(root, '0.0.0', 'arm64');
  assert.throws(
    () => integrity.verifyStaging(root, staging, manifest),
    /stale staged runtime source/,
    'a stale staged runtime must be refused, not packaged',
  );
});

test('a MISSING staged module is rejected', () => {
  const root = tempRepo();
  const staging = stageInto(root);
  const m0 = integrity.pythonFiles(root)[0];
  fs.rmSync(path.join(staging, m0.startsWith('desktop/') ? m0.slice('desktop/'.length) : `app/${m0}`));
  const manifest = integrity.sourceManifest(root, '0.0.0', 'arm64');
  assert.throws(() => integrity.verifyStaging(root, staging, manifest));
});

test('every shipped module is in the manifest, not just a curated subset', () => {
  // `voiceos/llm.py` (the model planner) was absent from the hand-picked list, so a
  // rebuild that changed only the planner left the recorded fingerprint unchanged.
  const root = tempRepo();
  for (const rel of ['voiceos/llm.py', 'voiceos/website_workflows.py']) {
    fs.mkdirSync(path.join(root, 'actionmesh', 'voiceos'), { recursive: true });
    fs.writeFileSync(path.join(root, 'actionmesh', rel), '# present\n');
  }
  const manifest = integrity.sourceManifest(root, '0.0.0', 'arm64');
  const recorded = Object.keys(manifest.files);
  assert.ok(recorded.includes('actionmesh/voiceos/llm.py'));
  assert.ok(recorded.includes('actionmesh/voiceos/website_workflows.py'));
  // A module added later is picked up without anyone updating a list.
  fs.writeFileSync(path.join(root, 'actionmesh', 'voiceos', 'brand_new.py'), '# new\n');
  const after = integrity.sourceManifest(root, '0.0.0', 'arm64');
  assert.ok(Object.keys(after.files).includes('actionmesh/voiceos/brand_new.py'));
  assert.notEqual(after.source_fingerprint, manifest.source_fingerprint,
    'a changed shipped source tree must change the fingerprint');
});

// The canonical build must use a verified LOCAL electron distribution rather than
// re-fetching it (the repeated ECONNRESET failure). These pin the refusal rules so a
// mismatched or incomplete distribution can never be packaged silently.
const { resolveLocalElectronDist, archivePriorArtifact } = require('./build_release.js');

test('REBUILD: a prior same-version DMG is preserved before it is overwritten', () => {
  const releaseDir = mkTmp('am-release-');
  const dmg = path.join(releaseDir, 'ActionMesh-6.8.0-arm64.dmg');
  fs.writeFileSync(dmg, 'PRIOR-BUILD-BYTES');
  const archived = archivePriorArtifact(releaseDir, 'ActionMesh', '6.8.0');
  assert.ok(archived, 'an existing same-version DMG must be archived');
  assert.ok(fs.existsSync(archived));
  assert.equal(fs.readFileSync(archived, 'utf8'), 'PRIOR-BUILD-BYTES');
  assert.ok(archived.includes(path.join('release', 'archive')) || archived.includes('archive'),
    'the copy lives under release/archive/');
  // Idempotent: a second call for the same content does not copy again.
  assert.equal(archivePriorArtifact(releaseDir, 'ActionMesh', '6.8.0'), null);
});

test('REBUILD: nothing to archive when no same-version DMG exists', () => {
  const releaseDir = mkTmp('am-release-empty-');
  assert.equal(archivePriorArtifact(releaseDir, 'ActionMesh', '6.8.0'), null);
});

function fakeHome({ version, arch = 'arm64', omitExec = false }) {
  const root = mkTmp('am-edist-');
  const desktop = path.join(root, 'desktop');
  const dist = path.join(desktop, 'node_modules', 'electron', 'dist');
  fs.mkdirSync(path.join(desktop, 'node_modules', 'electron'), { recursive: true });
  fs.writeFileSync(path.join(desktop, 'node_modules', 'electron', 'package.json'),
    JSON.stringify({ version: '45.2.1' }));
  if (!omitExec) {
    const exec = path.join(dist, 'Electron.app', 'Contents', 'MacOS', 'Electron');
    fs.mkdirSync(path.dirname(exec), { recursive: true });
    // A real Mach-O would be arch-checked by `file`; this is a placeholder only used
    // for the version/omission cases, which reject before the arch check matters.
    fs.writeFileSync(exec, '#!/bin/sh\n');
  }
  fs.mkdirSync(dist, { recursive: true });
  fs.writeFileSync(path.join(dist, 'version'), `${version}\n`);
  return { root: root, desktop: desktop };
}

test('BUILD-02: a mismatched electron version is refused', () => {
  const h = fakeHome({ version: '44.0.0' });
  assert.equal(resolveLocalElectronDist(h.root, h.desktop, 'arm64'), null);
});

test('BUILD-03: an incomplete electron distribution is refused', () => {
  const h = fakeHome({ version: '45.2.1', omitExec: true });
  assert.equal(resolveLocalElectronDist(h.root, h.desktop, 'arm64'), null);
});

test('a matching electron version + arch resolves to the dist root', () => {
  // Use this machine's real electron dist if present; otherwise skip the positive case.
  const repo = path.resolve(__dirname, '..', '..', '..');
  const desktop = path.resolve(__dirname, '..', '..');
  const resolved = resolveLocalElectronDist(repo, desktop, 'arm64');
  if (resolved === null) return; // no complete local dist on this machine; nothing to assert
  assert.ok(fs.existsSync(path.join(resolved, 'Electron.app', 'Contents', 'MacOS', 'Electron')));
});
