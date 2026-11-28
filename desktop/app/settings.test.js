'use strict';
/**
 * SettingsStore persistence.
 *
 * `SettingsStore.get` and `update` both filter through `DEFAULTS`, so a key that is
 * written but never declared is silently dropped — the write appears to succeed and
 * the read returns `undefined` on the next call. That is exactly how a privacy
 * declaration could be saved, ignored, and then misreported as "unknown upstream".
 * These tests round-trip through a real file, because an in-memory assertion would
 * not have caught it.
 */
const test = require('node:test');
const assert = require('node:assert/strict');
const fs = require('node:fs');
const os = require('node:os');
const path = require('node:path');
const { SettingsStore, DEFAULTS } = require('./settings');

function tempStore() {
  const dir = fs.mkdtempSync(path.join(os.tmpdir(), 'actionmesh-settings-'));
  const safeStorage = {
    isEncryptionAvailable: () => true,
    // Not encryption; this file is not testing safeStorage, and a reversible stand-in
    // keeps the secret round-trip observable.
    encryptString: (value) => Buffer.from(value, 'utf8'),
    decryptString: (buffer) => buffer.toString('utf8'),
  };
  const store = new SettingsStore({ userDataDir: dir, safeStorage });
  return {
    store,
    dir,
    reopen: () => new SettingsStore({ userDataDir: dir, safeStorage }),
    cleanup: () => fs.rmSync(dir, { recursive: true, force: true }),
  };
}

test('the local-inference declaration is declared for every lane and the legacy slot', () => {
  for (const key of [
    'purpose_chat_local_inference',
    'purpose_reasoning_local_inference',
    'purpose_image_local_inference',
    'purpose_audio_local_inference',
    'providerLocalInference',
  ]) {
    assert.ok(key in DEFAULTS, `${key} must be in DEFAULTS or update() will drop it`);
  }
});

test('the local-inference declaration round-trips through a relaunch', () => {
  const { store, reopen, cleanup } = tempStore();
  try {
    store.update({ purpose_reasoning_local_inference: true });
    // The write must be readable in the same process...
    assert.equal(store.get('purpose_reasoning_local_inference'), true);
    // ...and after a fresh store loads the same file. This is the assertion the
    // DEFAULTS-omitted bug would have failed.
    const reloaded = reopen();
    assert.equal(reloaded.get('purpose_reasoning_local_inference'), true);
  } finally {
    cleanup();
  }
});

test('clearing the declaration persists as false, not as a missing key', () => {
  const { store, reopen, cleanup } = tempStore();
  try {
    store.update({ purpose_reasoning_local_inference: true });
    store.update({ purpose_reasoning_local_inference: false });
    assert.equal(reopen().get('purpose_reasoning_local_inference'), false);
  } finally {
    cleanup();
  }
});

test('an undeclared key is still refused, so the guard is not vacuous', () => {
  const { store, cleanup } = tempStore();
  try {
    store.update({ not_a_real_setting: true });
    assert.equal(store.get('not_a_real_setting'), undefined);
  } finally {
    cleanup();
  }
});
