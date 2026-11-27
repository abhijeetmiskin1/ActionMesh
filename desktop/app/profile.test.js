'use strict';
const test = require('node:test');
const assert = require('node:assert/strict');
const fs = require('node:fs');
const os = require('node:os');
const path = require('node:path');
const { hasExplicitProfile, resolveProfile } = require('./profile');

test('acceptance build distinguishes explicit profile selection from the default', () => {
  assert.equal(hasExplicitProfile(['--actionmesh-profile', '/tmp/test-profile'], {}), true);
  assert.equal(hasExplicitProfile(['--user-data-dir=/tmp/test-profile'], {}), true);
  assert.equal(hasExplicitProfile([], { ACTIONMESH_PROFILE_DIR: '/tmp/test-profile' }), true);
  assert.equal(hasExplicitProfile([], {}), false);
});

test('profile resolver selects and canonicalizes explicit profile before app startup', () => {
  const root = fs.mkdtempSync(path.join(os.tmpdir(), 'actionmesh-profile-'));
  const profile = path.join(root, 'isolated');
  const selected = resolveProfile(['--user-data-dir', profile]);
  assert.equal(selected.path, fs.realpathSync(profile));
  assert.equal(selected.id.length, 24);
  assert.equal(resolveProfile([`--actionmesh-profile=${profile}`]).id, selected.id);
  fs.rmSync(root, { recursive: true, force: true });
});

test('distinct profiles have distinct identities and same profile resolves identically', () => {
  const root = fs.mkdtempSync(path.join(os.tmpdir(), 'actionmesh-profile-'));
  const a = resolveProfile(['--actionmesh-profile', path.join(root, 'a')]);
  const again = resolveProfile(['--actionmesh-profile', path.join(root, 'a')]);
  const b = resolveProfile(['--actionmesh-profile', path.join(root, 'b')]);
  assert.equal(a.id, again.id);
  assert.notEqual(a.id, b.id);
  fs.rmSync(root, { recursive: true, force: true });
});

test('conflicting and relative profile arguments fail closed', () => {
  const root = fs.mkdtempSync(path.join(os.tmpdir(), 'actionmesh-profile-'));
  assert.throws(() => resolveProfile(['--actionmesh-profile', path.join(root, 'a'), '--user-data-dir', path.join(root, 'b')]), /conflicting/);
  assert.throws(() => resolveProfile(['--actionmesh-profile', 'relative/profile']), /absolute/);
  fs.rmSync(root, { recursive: true, force: true });
});

test('symlink spellings resolve to the same profile identity', () => {
  const root = fs.mkdtempSync(path.join(os.tmpdir(), 'actionmesh-profile-'));
  const real = path.join(root, 'real');
  const alias = path.join(root, 'alias');
  fs.mkdirSync(real);
  fs.symlinkSync(real, alias);
  assert.equal(resolveProfile(['--actionmesh-profile', real]).id, resolveProfile(['--actionmesh-profile', alias]).id);
  fs.rmSync(root, { recursive: true, force: true });
});

test('duplicate profile arguments that resolve through a symlink are one canonical profile', () => {
  const root = fs.mkdtempSync(path.join(os.tmpdir(), 'actionmesh-profile-'));
  const real = path.join(root, 'real');
  const alias = path.join(root, 'alias');
  fs.mkdirSync(real);
  fs.symlinkSync(real, alias);
  const selected = resolveProfile(['--actionmesh-profile', real, '--user-data-dir', alias]);
  assert.equal(selected.path, fs.realpathSync(real));
  fs.rmSync(root, { recursive: true, force: true });
});
