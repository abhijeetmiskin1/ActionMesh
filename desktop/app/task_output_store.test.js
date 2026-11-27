'use strict';

const assert = require('node:assert/strict');
const crypto = require('node:crypto');
const fs = require('node:fs');
const os = require('node:os');
const path = require('node:path');
const test = require('node:test');
const { TaskOutputStore, RETENTION_MS } = require('./task_output_store');

function encryptedStorage() {
  const key = crypto.randomBytes(32);
  return {
    isEncryptionAvailable: () => true,
    encryptString(text) {
      const iv = crypto.randomBytes(12);
      const cipher = crypto.createCipheriv('aes-256-gcm', key, iv);
      const ciphertext = Buffer.concat([cipher.update(text, 'utf8'), cipher.final()]);
      return Buffer.concat([iv, cipher.getAuthTag(), ciphertext]);
    },
    decryptString(blob) {
      const data = Buffer.from(blob);
      const decipher = crypto.createDecipheriv('aes-256-gcm', key, data.subarray(0, 12));
      decipher.setAuthTag(data.subarray(12, 28));
      return Buffer.concat([decipher.update(data.subarray(28)), decipher.final()]).toString('utf8');
    },
  };
}

test('task output is encrypted at rest and bound to the profile and run id', () => {
  const profileDir = fs.mkdtempSync(path.join(os.tmpdir(), 'actionmesh-task-output-'));
  const safeStorage = encryptedStorage();
  const store = new TaskOutputStore({ profileDir, profileId: 'profile-a', safeStorage });
  const runId = 'a'.repeat(32);
  assert.equal(store.save(runId, { execution_id:'execution', stdout:'secret stdout\nAPI_KEY=sk-12345678901234567890', stderr:'error', truncated:false, digest:'digest' }), true);
  const artifact = fs.readFileSync(path.join(profileDir, 'task-output', `${runId}.bin`));
  assert.equal(artifact.includes(Buffer.from('secret stdout')), false);
  assert.equal(fs.statSync(path.join(profileDir, 'task-output')).mode & 0o077, 0);
  assert.equal(store.load(runId).stdout, 'secret stdout\nAPI_KEY=[REDACTED]');
  assert.equal(new TaskOutputStore({ profileDir, profileId:'profile-b', safeStorage }).load(runId), null);
  fs.writeFileSync(path.join(profileDir, 'task-output', `${runId}.bin`), Buffer.from('corrupt'));
  assert.equal(store.load(runId), null);
  assert.throws(() => store.load('../escape'), /invalid task run id/);
  assert.equal(store.save('e'.repeat(32), { stdout:'x'.repeat(128 * 1024 + 1), stderr:'' }), false);
  fs.rmSync(profileDir, { recursive:true, force:true });
});

test('task output refuses storage without encryption and expires by retention policy', () => {
  const profileDir = fs.mkdtempSync(path.join(os.tmpdir(), 'actionmesh-task-output-'));
  let now = Date.now();
  const safeStorage = encryptedStorage();
  const store = new TaskOutputStore({ profileDir, profileId:'profile-a', safeStorage, now:() => now });
  const runId = 'b'.repeat(32);
  assert.equal(new TaskOutputStore({ profileDir, profileId:'profile-a', safeStorage:{ isEncryptionAvailable:() => false } })
    .save(runId, { stdout:'must not persist', stderr:'' }), false);
  assert.equal(store.save(runId, { stdout:'bounded', stderr:'' }), true);
  now += RETENTION_MS + 1_000;
  assert.equal(store.load(runId), null);
  fs.rmSync(profileDir, { recursive:true, force:true });
});

test('task output refuses symlink escapes from the profile cache', () => {
  const profileDir = fs.mkdtempSync(path.join(os.tmpdir(), 'actionmesh-task-output-'));
  const outside = fs.mkdtempSync(path.join(os.tmpdir(), 'actionmesh-output-outside-'));
  const safeStorage = encryptedStorage();
  const store = new TaskOutputStore({ profileDir, profileId:'profile-a', safeStorage });
  fs.symlinkSync(outside, path.join(profileDir, 'task-output'));
  assert.throws(() => store.save('c'.repeat(32), { stdout:'secret', stderr:'' }), /inside the active profile/);
  fs.unlinkSync(path.join(profileDir, 'task-output'));
  fs.mkdirSync(path.join(profileDir, 'task-output'));
  const external = path.join(outside, 'd'.repeat(32) + '.bin');
  fs.writeFileSync(external, 'not an artifact');
  fs.symlinkSync(external, path.join(profileDir, 'task-output', 'd'.repeat(32) + '.bin'));
  assert.equal(store.load('d'.repeat(32)), null);
  fs.rmSync(profileDir, { recursive:true, force:true });
  fs.rmSync(outside, { recursive:true, force:true });
});

test('task output cache evicts beyond its bounded artifact count', () => {
  const profileDir = fs.mkdtempSync(path.join(os.tmpdir(), 'actionmesh-task-output-'));
  const store = new TaskOutputStore({ profileDir, profileId:'profile-a', safeStorage:encryptedStorage() });
  for (let index = 0; index < 201; index += 1) {
    assert.equal(store.save(index.toString(16).padStart(32, '0'), { stdout:`run-${index}`, stderr:'' }), true);
  }
  assert.equal(fs.readdirSync(path.join(profileDir, 'task-output')).filter((name) => name.endsWith('.bin')).length, 200);
  assert.equal(store.load((0).toString(16).padStart(32, '0')), null);
  assert.equal(store.load((200).toString(16).padStart(32, '0')).stdout, 'run-200');
  fs.rmSync(profileDir, { recursive:true, force:true });
});
