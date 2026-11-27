'use strict';

const fs = require('node:fs');
const path = require('node:path');
const crypto = require('node:crypto');

const MAX_ARTIFACT_BYTES = 160 * 1024;
const MAX_ARTIFACTS = 200;
const RETENTION_MS = 14 * 24 * 60 * 60 * 1000;
const ID_PATTERN = /^[a-f0-9]{32}$/;

function redactOutput(text) {
  return text
    .replace(/(authorization\s*[:=]\s*bearer\s+)[^\s"'`]+/gi, '$1[REDACTED]')
    .replace(/\bbearer\s+[A-Za-z0-9._~+/-]{12,}/gi, 'Bearer [REDACTED]')
    .replace(/((?:api[_-]?key|access[_-]?token|refresh[_-]?token|client[_-]?secret|password|secret)\s*[:=]\s*)(?:"[^"]*"|'[^']*'|[^\s,;]+)/gi, '$1[REDACTED]')
    .replace(/\bsk-[A-Za-z0-9_-]{12,}\b/g, '[REDACTED_API_KEY]')
    .replace(/\bgh[pousr]_[A-Za-z0-9]{20,}\b/g, '[REDACTED_GITHUB_TOKEN]');
}

/** Encrypted, bounded per-profile cache for explicitly requested task output. */
class TaskOutputStore {
  constructor({ profileDir, profileId, safeStorage, now = Date.now }) {
    this.profileDir = fs.realpathSync(path.resolve(profileDir));
    this.directory = path.join(this.profileDir, 'task-output');
    this.profileId = profileId;
    this.safeStorage = safeStorage;
    this.now = now;
  }

  available() {
    try { return Boolean(this.safeStorage && this.safeStorage.isEncryptionAvailable()); }
    catch { return false; }
  }

  sanitize(body) {
    return {
      ...body,
      stdout: redactOutput(typeof body?.stdout === 'string' ? body.stdout : ''),
      stderr: redactOutput(typeof body?.stderr === 'string' ? body.stderr : ''),
    };
  }

  digestBody(body) {
    return crypto.createHash('sha256')
      .update(`${body.stdout || ''}\0${body.stderr || ''}`, 'utf8').digest('hex');
  }

  _path(runId) {
    if (!ID_PATTERN.test(runId)) throw new Error('invalid task run id');
    return path.join(this.directory, `${runId}.bin`);
  }

  _prune() {
    let files;
    try { files = fs.readdirSync(this.directory).filter((name) => ID_PATTERN.test(name.replace(/\.bin$/, '')) && name.endsWith('.bin')); }
    catch { return; }
    const cutoff = this.now() - RETENTION_MS;
    const entries = files.map((name) => {
      const file = path.join(this.directory, name);
      try {
        const stat = fs.lstatSync(file);
        if (stat.isSymbolicLink() || !stat.isFile()) return null;
        if (stat.mtimeMs < cutoff) fs.unlinkSync(file);
        return { file, mtime: stat.mtimeMs };
      } catch { return null; }
    }).filter(Boolean).sort((a, b) => b.mtime - a.mtime);
    for (const entry of entries.slice(MAX_ARTIFACTS)) {
      try { fs.unlinkSync(entry.file); } catch { /* retention is best effort */ }
    }
  }

  save(runId, body) {
    if (!this.available()) return false;
    const sanitized = this.sanitize(body);
    const stdout = sanitized.stdout;
    const stderr = sanitized.stderr;
    if (Buffer.byteLength(stdout) + Buffer.byteLength(stderr) > 128 * 1024) return false;
    const record = {
      version: 1, profileId: this.profileId, runId, savedAt: new Date(this.now()).toISOString(),
      executionId: body.execution_id, digest: this.digestBody(sanitized), truncated: body.truncated === true,
      stdout, stderr,
    };
    const clear = Buffer.from(JSON.stringify(record), 'utf8');
    if (clear.length > MAX_ARTIFACT_BYTES) return false;
    const encrypted = this.safeStorage.encryptString(clear.toString('utf8'));
    fs.mkdirSync(this.directory, { recursive: true, mode: 0o700 });
    const directoryStat = fs.lstatSync(this.directory);
    const directoryReal = fs.realpathSync(this.directory);
    if (!directoryStat.isDirectory() || directoryStat.isSymbolicLink()
        || (directoryReal !== this.profileDir && !directoryReal.startsWith(`${this.profileDir}${path.sep}`))) {
      throw new Error('task output cache must remain inside the active profile');
    }
    try { fs.chmodSync(this.directory, 0o700); } catch { /* inherited secure parent permissions */ }
    const target = this._path(runId);
    const temporary = `${target}.${crypto.randomBytes(8).toString('hex')}.tmp`;
    const descriptor = fs.openSync(temporary, 'wx', 0o600);
    try {
      fs.writeFileSync(descriptor, encrypted);
      fs.fsyncSync(descriptor);
    } finally { fs.closeSync(descriptor); }
    fs.renameSync(temporary, target);
    try { fs.chmodSync(target, 0o600); } catch { /* mode was set at creation */ }
    this._prune();
    return true;
  }

  load(runId) {
    if (!this.available()) return null;
    let encrypted;
    const target = this._path(runId);
    try {
      const stat = fs.lstatSync(target);
      if (stat.isSymbolicLink() || !stat.isFile() || (stat.mode & 0o077) !== 0) return null;
      if (this.now() - stat.mtimeMs > RETENTION_MS) {
        fs.unlinkSync(target);
        return null;
      }
      encrypted = fs.readFileSync(target);
    }
    catch { return null; }
    if (encrypted.length > MAX_ARTIFACT_BYTES) return null;
    try {
      const value = JSON.parse(this.safeStorage.decryptString(encrypted));
      if (value.version !== 1 || value.profileId !== this.profileId || value.runId !== runId
          || typeof value.stdout !== 'string' || typeof value.stderr !== 'string'
          || Buffer.byteLength(value.stdout) + Buffer.byteLength(value.stderr) > 128 * 1024) return null;
      if (typeof value.digest !== 'string' || this.digestBody(value) !== value.digest) return null;
      return value;
    } catch { return null; }
  }
}

module.exports = { TaskOutputStore, MAX_ARTIFACTS, MAX_ARTIFACT_BYTES, RETENTION_MS, redactOutput };
