'use strict';
const assert = require('node:assert/strict');
const fs = require('node:fs');
const os = require('node:os');
const path = require('node:path');
const test = require('node:test');
const { ensurePrivateSocketDir } = require('./socket_dir');

// Create a disposable dir and remove it after the test, so a test run does not leave
// am-sockdir-* directories behind (a lifecycle bug this campaign found).
const created = [];
test.after(() => {
  for (const dir of created) {
    try { fs.rmSync(dir, { recursive: true, force: true }); } catch { /* best effort */ }
  }
});
function tmpdir() {
  const dir = fs.mkdtempSync(path.join(os.tmpdir(), 'am-sockdir-'));
  created.push(dir);
  return dir;
}

test('a fresh private dir is created 0700', () => {
  const root = tmpdir();
  const dir = path.join(root, 'actionmesh-x');
  ensurePrivateSocketDir(dir);
  const mode = fs.lstatSync(dir).mode & 0o777;
  assert.equal(mode, 0o700);
});

test('an over-permissive existing dir is tightened to 0700', () => {
  const root = tmpdir();
  const dir = path.join(root, 'shared');
  fs.mkdirSync(dir, { mode: 0o755 });
  ensurePrivateSocketDir(dir);
  assert.equal(fs.lstatSync(dir).mode & 0o777, 0o700);
});

test('a symlinked directory is refused', () => {
  const root = tmpdir();
  const real = path.join(root, 'real'); fs.mkdirSync(real);
  const link = path.join(root, 'link'); fs.symlinkSync(real, link);
  assert.throws(() => ensurePrivateSocketDir(link), /non-directory/);
});

test('a directory owned by another user is refused', () => {
  const root = tmpdir();
  assert.throws(
    () => ensurePrivateSocketDir(root, { getuid: () => (process.getuid() + 1) }),
    /owned by another user/);
});

test('a plain file where the dir should be is refused', () => {
  const root = tmpdir();
  const notADir = path.join(root, 'file');
  fs.writeFileSync(notADir, 'x');
  assert.throws(() => ensurePrivateSocketDir(notADir), /non-directory/);
});
