'use strict';
/**
 * Settings and native credential storage.
 *
 * Two kinds of value live here and they are kept apart on purpose:
 *
 *  * preferences (port, device name, shortcut, allowed commands) — plain JSON;
 *  * secrets (an external server's API key, a model transport key) — encrypted with
 *    Electron's safeStorage, which on Linux is the Secret Service (libsecret) via
 *    the OS keyring. If safeStorage is unavailable the setting is refused, never
 *    written in clear text, because "it did not save" is a recoverable annoyance and
 *    "your key is in a plaintext config file" is not.
 *
 * The managed backend's own loopback key never reaches this file at all: it is
 * minted into memory at launch (see backend.js) so a copy of the profile directory
 * does not hand out control of a server that is no longer running.
 */
const fs = require('fs');
const path = require('path');

const SECRET_KEYS = [
  'externalApiKey',
  'providerApiKey',       // legacy; retained for compatibility
  'chatApiKey',           // NEW - chat/reasoning text providers
  'reasoningApiKey',      // NEW - reasoning-only providers (can alias chat)
  'imageApiKey',          // NEW - image generation providers
  'audioApiKey',          // Audio transcription
  'githubReadToken',
  'driveReadToken',
];

const DEFAULTS = {
  backendMode: 'managed', // 'managed' | 'external'
  externalBaseUrl: '',
  agentEnabled: true,
  workspaceRoot: '',
  // The operator's standing policy FILE (absolute). This names a file the operator
  // owns; the app never writes rules here and no model/MCP/skill/body can add one.
  // Empty means fail-closed: every action is denied. Setting it only points the
  // backend at the file — the policy engine still decides each action.
  policyFile: '',
  allowShell: false,
  // C38: a consent boundary of its own. Screen capture and accessibility inspection
  // are what a person means by "can see my screen", which is not what they mean by
  // "can run tests" — so one never turns on the other.
  allowDesktop: false,
  allowedCommands: ['python3', 'bash', 'sh'],
  // C42: the browser drive and media controls each have their own consent
  // boundary, exactly like shell and desktop. A browser on another person's
  // machine is "can open pages", and media control is "can drive my player" —
  // neither is what "can run tests" means — so none of them turns on another.
  allowBrowser: false,
  allowGithubRead: false,
  allowDriveRead: false,
  allowMedia: false,
  deviceId: 'laptop-1',
  deviceName: 'This laptop',
  voiceTasksFile: '',
  shortcut: 'CommandOrControl+Shift+Space',
  shortcutEnabled: true,
  notificationsEnabled: true,
  providerName: '',
  providerEndpoint: '',
  providerModel: '',
  providerTimeout: 12,
  providerDefault: false,
  providerLocalInference: false,
  // Per-purpose provider routing: chat, reasoning, image, audio. These are settings
  // (not secrets): which provider, which model, which endpoint, how long to wait.
  // `purpose_chat_*` is also the migration home for the legacy single provider.
  purpose_chat_provider: '',
  purpose_chat_model: '',
  purpose_chat_endpoint: '',
  purpose_chat_timeout: 12,
  purpose_chat_local_inference: false,
  purpose_reasoning_provider: '',
  purpose_reasoning_model: '',
  purpose_reasoning_endpoint: '',
  purpose_reasoning_timeout: 12,
  purpose_reasoning_local_inference: false,
  purpose_image_provider: '',
  purpose_image_model: '',
  purpose_image_endpoint: '',
  purpose_image_timeout: 12,
  purpose_image_local_inference: false,
  voiceTranscriptionLanguage: 'en',
  // Appearance: 'light' | 'dark' | 'system'. A preference, not a secret; the renderer
  // applies it as `documentElement.dataset.theme` and follows the OS on 'system'.
  appearance: 'light',
  purpose_audio_provider: '',
  purpose_audio_model: '',
  purpose_audio_endpoint: '',
  purpose_audio_timeout: 12,
  purpose_audio_local_inference: false,
  // Cached only so a choice survives a restart; never the key itself.
  lastActor: 'desktop-user',
  // First-run onboarding (Agent 6). Never flipped silently — finish writes it once.
  onboardingCompleted: false,
};

class SettingsStore {
  constructor({ userDataDir, safeStorage, decryptSecrets = true }) {
    this.file = path.join(userDataDir, 'settings.json');
    this.safeStorage = safeStorage;
    this.values = { ...DEFAULTS };
    this.secrets = {}; // in-memory copy, decrypted
    this.secretStatus = {}; // key -> 'stored' | 'unavailable' | 'unreadable' | 'deferred' | 'cleared'
    this.sealedSecrets = {}; // on-disk ciphertext, decrypted by loadSecrets()
    this.pendingSecrets = {}; // typed before the keychain answer was known; memory only
    this.secretsLoaded = false;
    this.encryptionKnown = undefined; // undefined while the async warm-up is pending
    this.encryptionPending = null;
    this.load();
    // Decryption is the Keychain read that can block on a macOS authorization prompt,
    // and a blocked Keychain thread is never joined during teardown. Ordinary launches
    // ask for it here, deliberately off the startup path (main.js warms the answer
    // first). `decryptSecrets: false` skips even that; the packaged acceptance uses it
    // because those Keychain calls need an authorization this harness must not fake.
    if (decryptSecrets) void this.loadSecrets();
  }

  encryptionAvailable() {
    // Cache only. The synchronous `safeStorage.isEncryptionAvailable()` is a Keychain
    // query that blocks on a macOS authorization prompt, and the renderer asks for
    // provider status during boot; running it here froze the whole shell. Until the
    // one async warm-up answers, the honest answer is "not available", which fails
    // closed and lets the UI paint.
    return this.encryptionKnown === true;
  }

  /**
   * Warm the keychain answer without blocking the main thread.
   *
   * On a fresh macOS security session the first Keychain query can show an
   * authorization prompt and stay blocked until it is answered. That prompt also
   * parks a Security framework thread, and Chromium's teardown joins its worker
   * threads — which is why an app that touched the Keychain could answer `app.exit()`
   * and still never terminate. One asynchronous query at startup keeps the answer a
   * cache hit; callers that need more than the cache use `loadSecrets()` after this
   * settles.
   */
  async warmEncryptionStatus() {
    if (this.encryptionKnown !== undefined) return this.encryptionKnown;
    if (this.encryptionPending) return this.encryptionPending;
    this.encryptionPending = (async () => {
      try {
        const available = this.safeStorage && this.safeStorage.isAsyncEncryptionAvailable
          ? await this.safeStorage.isAsyncEncryptionAvailable()
          : this.safeStorage.isEncryptionAvailable();
        this.encryptionKnown = Boolean(available);
      } catch {
        this.encryptionKnown = false;
      }
      this.encryptionPending = null;
      return this.encryptionKnown;
    })();
    return this.encryptionPending;
  }

  load() {
    let raw = {};
    try {
      raw = JSON.parse(fs.readFileSync(this.file, 'utf8'));
    } catch {
      raw = {};
    }
    for (const key of Object.keys(DEFAULTS)) {
      if (key in raw) this.values[key] = raw[key];
    }
    const sealed = raw.secrets && typeof raw.secrets === 'object' ? raw.secrets : {};
    this.sealedSecrets = sealed;
    for (const key of SECRET_KEYS) {
      if (key in sealed) this.secretStatus[key] = 'unreadable';
    }
  }

  /**
   * Decrypt the stored secrets, once, after the Keychain has been warmed.
   *
   * `secret()` is synchronous for every caller, so the plaintext has to be in
   * memory before it is asked for — but decrypting inside the constructor is what
   * froze launch: the first Keychain touch can block on a macOS authorization
   * prompt. `main.js` awaits this off the startup path and re-publishes identity
   * when it settles, so a prompt that is slow or refused only makes secrets
   * unavailable for that launch instead of preventing the app from starting.
   */
  async loadSecrets() {
    await this.warmEncryptionStatus();
    await this.resolvePendingSecrets();
    if (this.secretsLoaded) return;
    this.secretsLoaded = true;
    const sealed = this.sealedSecrets || {};
    for (const key of SECRET_KEYS) {
      if (!(key in sealed)) continue;
      try {
        const plain = this.safeStorage.decryptString(Buffer.from(sealed[key], 'base64'));
        this.secrets[key] = plain;
        this.secretStatus[key] = 'stored';
      } catch {
        this.secretStatus[key] = 'unreadable';
      }
    }
  }
  save() {
    this.writeFile();
  }

  /** Write the file. Only plaintext already in memory is encrypted here. */
  writeFile() {
    const sealed = {};
    for (const key of SECRET_KEYS) {
      if (!this.secrets[key]) continue;
      sealed[key] = this.safeStorage.encryptString(this.secrets[key]).toString('base64');
    }
    const payload = { ...this.values, secrets: sealed };
    fs.mkdirSync(path.dirname(this.file), { recursive: true });
    // 0600: even the encrypted blob is nobody else's business.
    fs.writeFileSync(this.file, JSON.stringify(payload, null, 2), { mode: 0o600 });
  }

  get(key) {
    return key in DEFAULTS ? this.values[key] : undefined;
  }

  /** A secret, for main-process use only. Never sent to the renderer. */
  secret(key) {
    return this.secrets[key] || '';
  }

  hasSecret(key) {
    return Boolean(this.secrets[key]);
  }

  /**
   * Whether any launch has ciphertext on disk, i.e. whether the keychain read is
   * worth waiting for. A profile with no stored credential (a fresh install, the
   * acceptance profile) answers false and is never delayed by the keychain.
   */
  hasStoredSecret() {
    return Object.keys(this.sealedSecrets || {}).length > 0
      || Object.keys(this.pendingSecrets).length > 0;
  }

  /**
   * Save a preference or a secret. Returns the settings the renderer may see —
   * every preference plus, per secret, whether one is held.
   *
   * A secret with no keychain answer yet is parked in `pendingSecrets` and resolved
   * by `resolvePendingSecrets()` once the warm-up settles; callers that show the user
   * an answer first (`purpose:configure`) await that warm-up themselves.
   */
  update(patch) {
    if (!patch || typeof patch !== 'object') return this.public();
    for (const [key, value] of Object.entries(patch)) {
      if (key in DEFAULTS) {
        this.values[key] = value;
      } else if (SECRET_KEYS.includes(key)) {
        if (value === '' || value === null) {
          delete this.secrets[key];
          delete this.pendingSecrets[key];
          this.secretStatus[key] = 'cleared';
        } else if (this.encryptionKnown === undefined) {
          this.pendingSecrets[key] = String(value);
          this.secretStatus[key] = 'deferred';
        } else if (this.encryptionKnown) {
          this.secrets[key] = String(value);
          this.secretStatus[key] = 'stored';
        } else {
          // Refuse rather than persist. The renderer is told why.
          this.secretStatus[key] = 'unavailable';
        }
      }
    }
    this.save();
    return this.public();
  }

  /**
   * Persist deferred secrets once the keychain answer is known.
   *
   * The warm-up can fail (a declined or unreachable prompt). Then the honest answer
   * is refusal: the secret is dropped from memory and the status stays unavailable,
   * exactly as if the save had happened after a known refusal. Nothing is written in
   * plain text, and the ciphertext already on disk is untouched.
   */
  async resolvePendingSecrets() {
    if (!Object.keys(this.pendingSecrets).length) return this.public();
    await this.warmEncryptionStatus();
    if (this.encryptionKnown) {
      for (const [key, value] of Object.entries(this.pendingSecrets)) {
        this.secrets[key] = value;
        this.secretStatus[key] = 'stored';
      }
    } else {
      // The warm-up was refused or failed. Refusal is the honest answer, and the
      // deferred value is dropped from memory; it was never written in the clear.
      for (const key of Object.keys(this.pendingSecrets)) this.secretStatus[key] = 'unavailable';
    }
    this.pendingSecrets = {};
    this.save();
    return this.public();
  }

  /** What the UI is allowed to know: no key material, only presence. */
  public() {
    const secrets = {};
    for (const key of SECRET_KEYS) {
      secrets[key] = {
        present: Boolean(this.secrets[key]),
        status: this.secretStatus[key] || 'absent',
      };
    }
    return {
      ...this.values,
      secrets,
      encryptionAvailable: this.encryptionAvailable(),
      settingsFile: this.file,
      backendSnapshot: undefined,
    };
  }
}

module.exports = { SettingsStore, DEFAULTS };