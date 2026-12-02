'use strict';
// The packaging guard must reject a stale staged runtime. This is the regression for
// the defect where a direct electron-builder call packaged an outdated runtime/.
const assert = require('node:assert/strict');
const fs = require('node:fs');
const os = require('node:os');
const path = require('node:path');
const test = require('node:test');

const integrity = require('../bundle_integrity.js');

function tempRepo() {
  const root = fs.mkdtempSync(path.join(os.tmpdir(), 'am-guard-'));
  // Lay out the same repo-relative paths sourceManifest reads, with known content.
  for (const rel of integrity.PYTHON_FILES) {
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
  const staging = fs.mkdtempSync(path.join(os.tmpdir(), 'am-stage-'));
  for (const rel of integrity.PYTHON_FILES) {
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
  const r0 = integrity.PYTHON_FILES[0];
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
  const m0 = integrity.PYTHON_FILES[0];
  fs.rmSync(path.join(staging, m0.startsWith('desktop/') ? m0.slice('desktop/'.length) : `app/${m0}`));
  const manifest = integrity.sourceManifest(root, '0.0.0', 'arm64');
  assert.throws(() => integrity.verifyStaging(root, staging, manifest));
});
