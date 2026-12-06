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

test('the blocking sync query is never run by the availability probe nor the warm-up', async () => {
  // On this machine the synchronous isEncryptionAvailable() is what froze launch;
  // neither the cache read nor the warm-up may go through it.
  const dir = fs.mkdtempSync(path.join(os.tmpdir(), 'actionmesh-settings-'));
  const calls = [];
  const safeStorage = {
    isEncryptionAvailable: () => { calls.push('sync'); return true; },
    isAsyncEncryptionAvailable: async () => { calls.push('async'); return true; },
  };
  try {
    const store = new SettingsStore({ userDataDir: dir, safeStorage });
    assert.equal(store.encryptionAvailable(), false, 'unknown must fail closed, not query');
    await store.warmEncryptionStatus();
    assert.deepEqual(calls, ['async']);
    assert.equal(store.encryptionAvailable(), true);
  } finally {
    fs.rmSync(dir, { recursive: true, force: true });
  }
});

test('secrets are decrypted on demand, not in the constructor', async () => {
  const dir = fs.mkdtempSync(path.join(os.tmpdir(), 'actionmesh-settings-'));
  const safeStorage = {
    isEncryptionAvailable: () => true,
    isAsyncEncryptionAvailable: async () => true,
    encryptString: (value) => Buffer.from(value, 'utf8'),
    decryptString: (buffer) => buffer.toString('utf8'),
  };
  try {
    const store = new SettingsStore({ userDataDir: dir, safeStorage });
    // The plaintext must be in memory before hasSecret() answers; the answer is
    // asynchronous exactly because the read can block.
    await store.loadSecrets();
    store.update({ chatApiKey: 'k-123' });
    assert.equal(store.hasSecret('chatApiKey'), true);
    // A fresh store must not decrypt anything until asked to; that read is the
    // Keychain call that blocked startup.
    const reopened = new SettingsStore({ userDataDir: dir, safeStorage });
    await reopened.warmEncryptionStatus();
    assert.equal(reopened.hasSecret('chatApiKey'), false);
    await reopened.loadSecrets();
    assert.equal(reopened.hasSecret('chatApiKey'), true);
    assert.equal(reopened.secret('chatApiKey'), 'k-123');
  } finally {
    fs.rmSync(dir, { recursive: true, force: true });
  }
});

test('a secret saved before the keychain answer is known is deferred, then stored', async () => {
  const dir = fs.mkdtempSync(path.join(os.tmpdir(), 'actionmesh-settings-'));
  const safeStorage = {
    isEncryptionAvailable: () => { throw new Error('the sync query must never run'); },
    isAsyncEncryptionAvailable: async () => true,
    encryptString: (value) => Buffer.from(value, 'utf8'),
    decryptString: (buffer) => buffer.toString('utf8'),
  };
  try {
    const store = new SettingsStore({ userDataDir: dir, safeStorage });
    store.update({ chatApiKey: 'k-pending' });
    assert.equal(store.hasSecret('chatApiKey'), false);
    assert.equal(store.public().secrets.chatApiKey.status, 'deferred');
    // Nothing reached disk before the keychain answer was known.
    const raw = fs.readFileSync(path.join(dir, 'settings.json'), 'utf8');
    assert.ok(!raw.includes('k-pending'), 'a deferred key must not be written before the answer');
    await store.loadSecrets();
    assert.equal(store.secret('chatApiKey'), 'k-pending');
    assert.equal(store.public().secrets.chatApiKey.status, 'stored');
    // Committed once, to the normal sealed slot, and survives a relaunch.
    const reopened = new SettingsStore({ userDataDir: dir, safeStorage });
    await reopened.loadSecrets();
    assert.equal(reopened.secret('chatApiKey'), 'k-pending');
  } finally {
    fs.rmSync(dir, { recursive: true, force: true });
  }
});

test('a deferred secret becomes unavailable when the keychain is refused, never plaintext', async () => {
  const dir = fs.mkdtempSync(path.join(os.tmpdir(), 'actionmesh-settings-'));
  let available = false;
  const safeStorage = {
    isEncryptionAvailable: () => { throw new Error('the sync query must never run'); },
    isAsyncEncryptionAvailable: async () => available,
    encryptString: (value) => Buffer.from(value, 'utf8'),
    decryptString: (buffer) => buffer.toString('utf8'),
  };
  try {
    const store = new SettingsStore({ userDataDir: dir, safeStorage });
    store.update({ chatApiKey: 'k-pending' });
    await store.resolvePendingSecrets();
    assert.equal(store.public().secrets.chatApiKey.status, 'unavailable');
    assert.equal(store.hasSecret('chatApiKey'), false);
    const raw = fs.readFileSync(path.join(dir, 'settings.json'), 'utf8');
    assert.ok(!raw.includes('k-pending'), 'the refused key must not reach disk in clear text');
    available = true;
    // The answer is already known ("unavailable"), and a refused warm-up is not
    // re-asked: a save before the next launch's successful warm-up is refused, never
    // written in the clear.
    store.update({ chatApiKey: 'k-later' });
    assert.equal(store.public().secrets.chatApiKey.status, 'unavailable');
    assert.equal(store.secret('chatApiKey'), '');
    const after = fs.readFileSync(path.join(dir, 'settings.json'), 'utf8');
    assert.ok(!after.includes('k-later'), 'a refused key must not reach disk either');
  } finally {
    fs.rmSync(dir, { recursive: true, force: true });
  }
});

test('the constructor can skip the keychain read entirely', () => {
  const dir = fs.mkdtempSync(path.join(os.tmpdir(), 'actionmesh-settings-'));
  const calls = [];
  const safeStorage = {
    isEncryptionAvailable: () => { calls.push('sync'); return true; },
    isAsyncEncryptionAvailable: async () => { calls.push('async'); return true; },
    encryptString: (value) => Buffer.from(value, 'utf8'),
    decryptString: (buffer) => buffer.toString('utf8'),
  };
  try {
    const store = new SettingsStore({ userDataDir: dir, safeStorage });
    void store.warmEncryptionStatus();
    store.update({ chatApiKey: 'k-1' });
    // The acceptance profile never asks the keychain anything, so neither the
    // plaintext nor the availability answer is required to launch.
    const quiet = new SettingsStore({ userDataDir: dir, safeStorage, decryptSecrets: false });
    assert.equal(quiet.hasSecret('chatApiKey'), false);
    assert.equal(quiet.encryptionAvailable(), false, 'unknown must fail closed');
  } finally {
    fs.rmSync(dir, { recursive: true, force: true });
  }
});
