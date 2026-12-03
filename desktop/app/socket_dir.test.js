'use strict';
const assert = require('node:assert/strict');
const fs = require('node:fs');
const os = require('node:os');
const path = require('node:path');
const test = require('node:test');
const { ensurePrivateSocketDir } = require('./socket_dir');

test('a fresh private dir is created 0700', () => {
  const root = fs.mkdtempSync(path.join(os.tmpdir(), 'am-sockdir-'));
  const dir = path.join(root, 'actionmesh-x');
  ensurePrivateSocketDir(dir);
  const mode = fs.lstatSync(dir).mode & 0o777;
  assert.equal(mode, 0o700);
});

test('an over-permissive existing dir is tightened to 0700', () => {
  const root = fs.mkdtempSync(path.join(os.tmpdir(), 'am-sockdir-'));
  const dir = path.join(root, 'shared');
  fs.mkdirSync(dir, { mode: 0o755 });
  ensurePrivateSocketDir(dir);
  assert.equal(fs.lstatSync(dir).mode & 0o777, 0o700);
});

test('a symlinked directory is refused', () => {
  const root = fs.mkdtempSync(path.join(os.tmpdir(), 'am-sockdir-'));
  const real = path.join(root, 'real'); fs.mkdirSync(real);
  const link = path.join(root, 'link'); fs.symlinkSync(real, link);
  assert.throws(() => ensurePrivateSocketDir(link), /non-directory/);
});

test('a directory owned by another user is refused', () => {
  const root = fs.mkdtempSync(path.join(os.tmpdir(), 'am-sockdir-'));
  assert.throws(
    () => ensurePrivateSocketDir(root, { getuid: () => (process.getuid() + 1) }),
    /owned by another user/);
});

test('a plain file where the dir should be is refused', () => {
  const root = fs.mkdtempSync(path.join(os.tmpdir(), 'am-sockdir-'));
  const notADir = path.join(root, 'file');
  fs.writeFileSync(notADir, 'x');
  assert.throws(() => ensurePrivateSocketDir(notADir), /non-directory/);
});
