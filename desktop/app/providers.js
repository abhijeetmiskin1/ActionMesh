'use strict';
/**
 * AI provider adapters — main process only.
 *
 * The API key never leaves this process. It is read from the OS keyring by
 * `SettingsStore.secret()` and handed to `test()` as an argument; nothing here writes
 * it anywhere, returns it, or puts it in an error message. The renderer receives the
 * provider id, the model, and a *state* — never a credential and never a raw response.
 *
 * Two functions make network calls. `test()` is the "Test Connection" probe, called by
 * the button in the provider panel. `generate()` is the real completion call the
 * VoiceOS planner makes through the model bridge. A provider is never marked connected
 * because a key exists: the state is `missing_key` until a call is made, and
 * `connected` only on a 2xx from the provider's own endpoint.
 *
 * `generate()` returns the model's *proposal* as untrusted data. Nothing here decides
 * whether a proposal is allowed — the caller in Python validates every action name and
 * argument against the real registry. This file's only authority is over the transport.
 *
 * Two rules keep this from becoming a general-purpose HTTP client:
 *   * the destination is chosen from a closed table, never from the renderer — the one
 *     exception is `openai_compatible`, which allows HTTPS on port 443 or HTTP
 *     pinned to the loopback interface, with no userinfo or fragment;
 *   * responses are read to a fixed 4 KiB ceiling and only the status decides the
 *     state. A provider's error body can echo the request, so its text is never
 *     surfaced; every `detail` below is a sentence written in this file.
 *
 * This module reads no settings and touches no disk. Everything it needs arrives as an
 * argument, which is also what makes it testable without a network.
 */
const http = require('node:http');
const { randomUUID } = require('node:crypto');
const https = require('https');

const MAX_BODY = 4096;
const MAX_AUDIO_BYTES = 1024 * 1024;
/** Generation answers are JSON documents, not a status line, so they get a bigger cap. */
const MAX_GENERATION_BODY = 256 * 1024;
const DEFAULT_TIMEOUT_S = 12;
/** A model needs longer to think than a connection probe does. */
const GENERATION_TIMEOUT_S = 20;
const MIN_TIMEOUT_S = 1;
const MAX_TIMEOUT_S = 60;
const DEFAULT_MAX_TOKENS = 1024;
const MIN_MAX_TOKENS = 16;
const MAX_MAX_TOKENS = 8192;
const MAX_PROMPT_CHARS = 32 * 1024;
const ALLOWED_PORT = 443;

const SPECS = [
  {
    id: 'anthropic',
    label: 'Anthropic',
    implemented: true,
    requiresKey: true,
    requiresBaseUrl: false,
    defaultModel: 'claude-sonnet-5-5',
    models: ['claude-opus-5-5', 'claude-sonnet-5-5', 'claude-haiku-4-5-20251001'],
    unavailableReason: '',
  },
  {
    id: 'openai',
    label: 'OpenAI',
    implemented: true,
    requiresKey: true,
    requiresBaseUrl: false,
    defaultModel: 'gpt-4o',
    models: ['gpt-4o', 'gpt-4o-mini', 'gpt-4.1'],
    unavailableReason: '',
  },
  {
    id: 'gemini',
    label: 'Google Gemini',
    implemented: true,
    requiresKey: true,
    requiresBaseUrl: false,
    defaultModel: 'gemini-2.0-flash',
    models: ['gemini-2.0-flash', 'gemini-1.5-pro', 'gemini-1.5-flash'],
    unavailableReason: '',
  },
  {
    id: 'openai_compatible',
    label: 'OpenAI-compatible endpoint',
    implemented: true,
    requiresKey: true,
    requiresBaseUrl: true,
    defaultModel: '',
    models: [],
    unavailableReason: '',
  },
  {
    id: 'ollama',
    label: 'Ollama (local)',
    implemented: false,
    requiresKey: false,
    requiresBaseUrl: false,
    defaultModel: '',
    models: [],
    // Said plainly rather than half-wired: a probe that only checks a port would report
    // "connected" for a server that cannot answer a completion.
    unavailableReason:
      'No local runtime probe is wired in this build; use an OpenAI-compatible endpoint pointed at your Ollama server instead.',
  },
];

/**
 * Media adapters are separate from text. Only configured, implemented adapters
 * may receive a credential from the corresponding purpose.
 */
const MEDIA_SPECS = {
  image: [
    {
      id: 'openai_images',
      label: 'OpenAI Images',
      implemented: false,
      requiresKey: true,
      requiresBaseUrl: false,
      defaultModel: '',
      models: [],
      unavailableReason: 'Not wired in this build. An image adapter and a real probe must exist before a key is accepted.',
    },
    {
      id: 'stability',
      label: 'Stability AI',
      implemented: false,
      requiresKey: true,
      requiresBaseUrl: false,
      defaultModel: '',
      models: [],
      unavailableReason: 'Not wired in this build. An image adapter and a real probe must exist before a key is accepted.',
    },
    {
      id: 'replicate',
      label: 'Replicate',
      implemented: false,
      requiresKey: true,
      requiresBaseUrl: false,
      defaultModel: '',
      models: [],
      unavailableReason: 'Not wired in this build. An image adapter and a real probe must exist before a key is accepted.',
    },
  ],
  audio: [
    {
      id: 'openai_compatible_stt',
      label: 'OpenAI-compatible transcription',
      implemented: true,
      requiresKey: true,
      requiresBaseUrl: true,
      defaultModel: '',
      models: [],
      unavailableReason: '',
    },
    {
      id: 'elevenlabs',
      label: 'ElevenLabs',
      implemented: false,
      requiresKey: true,
      requiresBaseUrl: false,
      defaultModel: '',
      models: [],
      unavailableReason: 'Not wired in this build. An audio adapter and a real probe must exist before a key is accepted.',
    },
    {
      id: 'deepgram',
      label: 'Deepgram',
      implemented: false,
      requiresKey: true,
      requiresBaseUrl: false,
      defaultModel: '',
      models: [],
      unavailableReason: 'Not wired in this build. An audio adapter and a real probe must exist before a key is accepted.',
    },
    {
      id: 'openai_tts',
      label: 'OpenAI TTS',
      implemented: false,
      requiresKey: true,
      requiresBaseUrl: false,
      defaultModel: '',
      models: [],
      unavailableReason: 'Not wired in this build. An audio adapter and a real probe must exist before a key is accepted.',
    },
  ],
};

const TEXT_PURPOSES = ['chat', 'reasoning'];

/** The closed table for a purpose. Unknown purposes get no specs at all. */
function specsFor(purpose) {
  const p = String(purpose || '').trim().toLowerCase();
  if (Object.prototype.hasOwnProperty.call(MEDIA_SPECS, p)) return MEDIA_SPECS[p];
  if (!p || TEXT_PURPOSES.includes(p)) return SPECS;
  return [];
}

/**
 * The specs with no secret in them. A shallow copy per call so a renderer-side mutation
 * cannot reach the module's own table. Omitted purpose means the text table (the
 * pre-C42 behaviour), because the planner only knows the text adapters.
 */
function publicSpecs(purpose) {
  return specsFor(purpose).map((spec) => ({ ...spec, models: [...spec.models] }));
}

function specFor(id, purpose) {
  const wanted = String(id || '').trim();
  return specsFor(purpose).find((spec) => spec.id === wanted) || null;
}

/**
 * Whether this provider genuinely needs a credential for *this* configuration.
 *
 * The table says `openai_compatible` requires a key, and for a remote gateway it
 * does. But LM Studio, Ollama's compatible endpoint and other local runtimes on a
 * loopback address routinely accept requests with no key at all, and refusing them
 * would mean the one class of provider the privacy rules are most careful about is
 * the one that cannot be used. So the requirement is relaxed only for the exact
 * loopback form this file already pins: `http://` on 127.0.0.1, localhost or ::1.
 * Everything remote still needs one, because an unauthenticated remote call is not
 * a configuration this app should make easy.
 *
 * This lives here, beside `compatibleEndpoint`, so the probe, generation, discovery
 * and the bridge all ask the same function instead of each spelling the rule out.
 */
function needsKey(spec, provider, baseUrl) {
  if (!spec) return false;
  if (spec.requiresKey === false) return false;
  const id = String(provider || '').trim();
  if (id !== 'openai_compatible') return true;
  return !isLoopbackBaseUrl(baseUrl);
}

/** True only for the loopback forms `endpointError` already allows over plain HTTP. */
function isLoopbackBaseUrl(baseUrl) {
  let parsed;
  try {
    parsed = new URL(String(baseUrl || '').trim());
  } catch {
    return false;
  }
  return parsed.protocol === 'http:'
    && ['localhost', '127.0.0.1', '[::1]'].includes(parsed.hostname)
    && !parsed.username && !parsed.password;
}

/**
 * The auth header for an OpenAI-compatible call, or none at all.
 *
 * A local runtime that accepts keyless requests should receive no `Authorization`
 * header, not `Bearer ` with an empty token: the latter is a malformed credential and
 * some servers reject the request for it. Every other provider still sends its key,
 * because `needsKey` has already refused a keyless call to those.
 */
function compatibleHeaders(apiKey) {
  return apiKey ? { authorization: `Bearer ${apiKey}` } : {};
}

/** A short sentence for a state; the only thing the renderer ever shows. */
const STATE_TEXT = {
  not_configured: 'Not configured',
  missing_key: 'Missing API key',
  connecting: 'Connecting…',
  connected: 'Connected',
  invalid_credentials: 'Invalid credentials',
  provider_unavailable: 'Provider unavailable',
  timeout: 'Timeout',
  rate_limited: 'Rate limited',
};

function result(state, detail) {
  return { state, text: STATE_TEXT[state] || state, detail: detail || '' };
}

function clampTimeoutSeconds(value) {
  const seconds = Number(value);
  if (!Number.isFinite(seconds)) return DEFAULT_TIMEOUT_S;
  return Math.min(Math.max(seconds, MIN_TIMEOUT_S), MAX_TIMEOUT_S);
}

/**
 * Whether the key can be put in a header at all.
 *
 * A value containing CR, LF or another control character is not a key — it is a header
 * injection attempt, or a paste that went wrong. It is refused here so it can never
 * reach Node's header writer, and the sentence says nothing about the value.
 */
function keyIsHeaderSafe(apiKey) {
  return !/[\u0000-\u001f\u007f]/.test(apiKey);
}

/**
 * One request, https only, port 443 only, bounded, no redirects.
 *
 * `requestImpl` exists for the tests: injecting an https.request-shaped function is the
 * only way to prove the classification table without touching the network. `agent:
 * false` gives every probe its own connection, so a probe never reuses a pooled socket
 * and the transport has exactly the lifecycle this file describes.
 *
 * `method` defaults to POST because every provider *call* is one; model discovery is
 * the one read, and it passes GET. Both share this function so the URL checks, the
 * loopback pinning and the timeout clamp cannot diverge between writing and reading.
 */
function send(method, url, headers, body, timeoutSeconds, requestImpl, maxBody) {
  const timeoutMs = Math.round(clampTimeoutSeconds(timeoutSeconds) * 1000);
  const ceiling = Number.isFinite(maxBody) && maxBody > 0 ? maxBody : MAX_BODY;
  return new Promise((resolve) => {
    let settled = false;
    let timer = null;
    const done = (value) => {
      if (settled) return;
      settled = true;
      if (timer) clearTimeout(timer);
      resolve(value);
    };

    let parsed;
    try {
      parsed = new URL(url);
    } catch {
      done({ kind: 'invalid_url', status: 0 });
      return;
    }
    if (endpointError(parsed)) {
      done({ kind: 'invalid_url', status: 0 });
      return;
    }

    const local = parsed.protocol === 'http:';
    const impl = requestImpl || (local ? http.request : https.request);
    const hasBody = body !== undefined;
    const payload = !hasBody
      ? null
      : Buffer.isBuffer(body) ? body : Buffer.from(JSON.stringify(body), 'utf8');
    let req;
    try {
      req = impl({
        method,
        protocol: parsed.protocol,
        hostname: local ? '127.0.0.1' : parsed.hostname,
        port: local ? Number(parsed.port || 80) : ALLOWED_PORT,
        path: `${parsed.pathname}${parsed.search}`,
        headers: {
          'content-type': 'application/json',
          ...headers,
          ...(hasBody ? { 'content-length': payload.length } : {}),
        },
        timeout: timeoutMs,
        agent: false,
      }, (res) => {
        let text = '';
        res.setEncoding('utf8');
        res.on('data', (chunk) => {
          // Read at most `ceiling` and discard the rest. A probe's body is never
          // surfaced; the cap exists so a hostile or enormous response cannot be
          // buffered. Generation keeps its body, but under the same rule.
          if (text.length < ceiling) text += chunk.slice(0, ceiling - text.length);
        });
        res.on('end', () => done({ kind: 'response', status: res.statusCode || 0, body: text }));
        res.on('error', () => done({ kind: 'network', status: 0 }));
      });
    } catch {
      done({ kind: 'network', status: 0 });
      return;
    }

    // A hard deadline as well as the socket idle timeout: a peer that dribbles a byte
    // per second would otherwise keep resetting `timeout` indefinitely.
    timer = setTimeout(() => {
      try { req.destroy(); } catch { /* already gone */ }
      done({ kind: 'timeout', status: 0 });
    }, timeoutMs + 250);

    req.on('timeout', () => {
      try { req.destroy(); } catch { /* already gone */ }
      done({ kind: 'timeout', status: 0 });
    });
    req.on('error', (error) => {
      const code = error && error.code;
      if (code === 'ETIMEDOUT' || code === 'ABORT_ERR') {
        done({ kind: 'timeout', status: 0 });
      } else {
        done({ kind: 'network', status: 0 });
      }
    });
    try {
      if (payload) req.write(payload);
      req.end();
    } catch {
      done({ kind: 'network', status: 0 });
    }
  });
}

/** The POST-shaped call every provider request has always used. */
function post(url, headers, body, timeoutSeconds, requestImpl, maxBody) {
  return send('POST', url, headers, body, timeoutSeconds, requestImpl, maxBody);
}

/** The GET used only by model discovery: a read, so it carries no body. */
function get(url, headers, timeoutSeconds, requestImpl, maxBody) {
  return send('GET', url, headers, undefined, timeoutSeconds, requestImpl, maxBody);
}

/**
 * The models an endpoint says it serves.
 *
 * Discovery is a *read*, and it is advisory: the model id a request will use is typed
 * by the person and stored. So a failure here reports what happened and offers no
 * list, rather than inventing one or falling back to a built-in table that would look
 * like the endpoint's own answer.
 *
 * Where each dialect keeps the list:
 *
 *  * OpenAI, and whatever speaks its protocol (LM Studio, Ollama's compatible
 *    endpoint, DeepSeek, and a 9Router-style gateway in front of any of them), answer
 *    ``GET /v1/models`` with ``{data: [{id}]}``;
 *  * Anthropic answers ``GET /v1/models`` with the same envelope but needs its
 *    ``x-api-key``/version headers, and has no ``/chat/completions`` at all;
 *  * Gemini keeps models under a different path and envelope entirely.
 *
 * Nothing here dials a host that was not in the lane's configuration, and nothing
 * returns a key. A response that does not match the expected envelope is reported as
 * a failure — guessing at a list would make "discovery" a fiction.
 *
 * A gateway that is not any of these (9Router in front of arbitrary providers, for
 * one) is configured as ``openai_compatible``: its base URL decides whether it is
 * loopback, and its own provenance declaration decides whether it counts as local.
 * The provider table deliberately does not grow one entry per gateway.
 */
const MODELS_BY_PROVIDER = {
  anthropic: { style: 'anthropic' },
  openai: { style: 'openai' },
  gemini: { style: 'gemini' },
  openai_compatible: { style: 'openai_compatible' },
};

/**
 * Trim, bound, de-duplicate and drop entries that are not usable model ids.
 *
 * Model ids are text an endpoint chose, so they are treated as untrusted input rather
 * than as data this app produced. A remote endpoint can echo the request back in a
 * field — the same reason no error body is ever surfaced — so an id that merely
 * contains the credential is dropped instead of handed to the renderer. The shape is
 * also bounded: a model id is a token, not a paragraph.
 */
function normaliseModels(entries, apiKey) {
  const seen = new Set();
  const out = [];
  for (const raw of entries) {
    const id = String(raw || '').trim();
    if (!id || id.length > 120 || seen.has(id)) continue;
    if (!/^[\w.:/@+-]+$/.test(id)) continue;
    if (apiKey && id.includes(apiKey)) continue;
    seen.add(id);
    out.push(id);
    // A picker longer than this is not a picker; the person can still type the id.
    if (out.length >= 200) break;
  }
  return out.sort((a, b) => a.localeCompare(b));
}

/**
 * List the models an endpoint reports.
 *
 * @param {{provider:string, baseUrl:string, apiKey:string, timeoutSeconds:number}} config
 * @param {{request?:Function}} [options]  https.request-shaped, injected by tests
 * @returns {Promise<{state:string, text:string, detail:string, models?:string[]}>}
 */
async function listModels(config, options = {}) {
  const source = config && typeof config === 'object' ? config : {};
  const provider = String(source.provider || '').trim();
  const baseUrl = String(source.baseUrl || '').trim();
  const apiKey = String(source.apiKey || '').trim();
  const requestImpl = options && options.request;

  const spec = specFor(provider, source.purpose);
  if (!spec) return result('not_configured', 'Choose a provider first.');
  if (!spec.implemented) {
    return result('provider_unavailable', spec.unavailableReason || 'This provider is not implemented.');
  }
  if (needsKey(spec, provider, baseUrl) && !apiKey) {
    return result('missing_key', 'No API key is stored for this provider.');
  }
  if (apiKey && !keyIsHeaderSafe(apiKey)) {
    return result('not_configured', 'The stored API key contains characters that cannot be sent in a header.');
  }

  let url;
  let headers;
  let style;
  if (provider === 'anthropic') {
    style = MODELS_BY_PROVIDER.anthropic.style;
    url = 'https://api.anthropic.com/v1/models';
    headers = { 'x-api-key': apiKey, 'anthropic-version': '2023-06-01' };
  } else if (provider === 'openai') {
    style = MODELS_BY_PROVIDER.openai.style;
    url = 'https://api.openai.com/v1/models';
    headers = { authorization: `Bearer ${apiKey}` };
  } else if (provider === 'gemini') {
    style = MODELS_BY_PROVIDER.gemini.style;
    url = 'https://generativelanguage.googleapis.com/v1beta/models'
      + `?key=${encodeURIComponent(apiKey)}`;
    headers = {};
  } else if (provider === 'openai_compatible') {
    style = MODELS_BY_PROVIDER.openai_compatible.style;
    if (!baseUrl) return result('not_configured', 'Enter the endpoint base URL.');
    const endpoint = compatibleEndpoint(baseUrl, 'models');
    if (endpoint.error) return result('provider_unavailable', endpoint.error);
    url = endpoint.url;
    headers = compatibleHeaders(apiKey);
  } else {
    return result('provider_unavailable', 'This provider is not implemented.');
  }

  const reply = await get(
    url, headers, source.timeoutSeconds, requestImpl, MAX_GENERATION_BODY
  );
  const verdict = classify(reply);
  if (verdict.state !== 'connected') return verdict;

  let body;
  try { body = JSON.parse(reply.body); } catch { /* fall through */ }
  let entries = [];
  if (style === 'gemini') {
    const rows = body && Array.isArray(body.models) ? body.models : null;
    if (!rows) return result('provider_unavailable', 'The endpoint did not return a model list.');
    for (const row of rows) {
      // Gemini reports "models/gemini-2.0-flash"; the id a request uses is the suffix.
      const name = row && typeof row.name === 'string' ? row.name : '';
      if (name) entries.push(name.replace(/^models\//, ''));
    }
  } else {
    const rows = body && Array.isArray(body.data) ? body.data : null;
    if (!rows) return result('provider_unavailable', 'The endpoint did not return a model list.');
    for (const row of rows) {
      if (row && typeof row.id === 'string') entries.push(row.id);
    }
  }
  const models = normaliseModels(entries, apiKey);
  if (!models.length) {
    return result('provider_unavailable', 'The endpoint reported no usable model ids.');
  }
  // The same boundary as generation: a transcript or a model id that echoes the key
  // is refused entire rather than edited, so what is returned is either the
  // provider's own bytes or nothing.
  if (carriesCredential(models, apiKey)) {
    return result(
      'provider_unavailable',
      'The endpoint returned the API key in its model list, so the list was refused.',
    );
  }
  return { ...result('connected', ''), models };
}

/**
 * Whether a provider's answer carries the credential back to us.
 *
 * A provider can echo the request — in a model's prose, in an error detail, in a
 * field we did not know about. The bridge holds a key in this process only long
 * enough to put it in a header, and nothing downstream (the peer, the log, the
 * renderer) may receive it back. So the answer is checked *as a whole* before it
 * crosses that boundary.
 *
 * The check is deliberately whole-response rather than field-by-field: a response
 * that echoes the key is not "mostly usable", and editing it to remove the key would
 * mean the validator downstream policed different bytes than the provider actually
 * returned. A contaminated answer is refused entire, and the caller is told why.
 *
 * Keys shorter than this cannot be told apart from ordinary text ("a", "123"), so
 * they are not scanned: a false positive here would reject working answers on a
 * configuration that was already broken in a different way.
 */
const MIN_SCANNABLE_KEY = 4;

function carriesCredential(value, apiKey, depth = 0) {
  if (!apiKey || apiKey.length < MIN_SCANNABLE_KEY) return false;
  if (depth > 32) return true; // a structure this deep is not an answer we asked for
  if (typeof value === 'string') return value.includes(apiKey);
  if (value === null || typeof value !== 'object') return false;
  if (Array.isArray(value)) {
    return value.some((item) => carriesCredential(item, apiKey, depth + 1));
  }
  return Object.values(value).some((item) => carriesCredential(item, apiKey, depth + 1));
}

/**
 * The token counts a provider reported, or ``null`` when it reported none.
 *
 * Every real provider puts usage in a different place, and some put it nowhere — a
 * local runtime under an OpenAI shim often sends no usage block at all. The rule is
 * the same as everywhere else in this product: an absent count is reported as
 * unknown, never as zero, because a mission budget that reads "0 tokens used" is a
 * budget nobody thinks to check.
 *
 * Only counts are read. Nothing here is inferred from prompt length: an estimate
 * presented as a measurement is the exact failure the budget exists to avoid.
 */
function usageFrom(provider, envelope) {
  const usage = envelope && typeof envelope === 'object' ? envelope.usage : null;
  if (provider === 'gemini') {
    const meta = envelope && typeof envelope === 'object' ? envelope.usageMetadata : null;
    if (!meta || typeof meta !== 'object') return null;
    const total = Number(meta.totalTokenCount);
    if (!Number.isFinite(total) || total < 0) return null;
    return { total_tokens: Math.round(total) };
  }
  if (!usage || typeof usage !== 'object') return null;
  // Anthropic: input_tokens + output_tokens. OpenAI and its compatible servers:
  // prompt_tokens + completion_tokens, or total_tokens when they send only that.
  const input = Number(usage.input_tokens ?? usage.prompt_tokens);
  const output = Number(usage.output_tokens ?? usage.completion_tokens);
  const total = Number(usage.total_tokens);
  if (Number.isFinite(input) && Number.isFinite(output)) {
    return { total_tokens: Math.round(input + output) };
  }
  if (Number.isFinite(total) && total >= 0) return { total_tokens: Math.round(total) };
  return null;
}

/** Status → state. The body is never consulted, so it can never be echoed. */
function classify(probe) {
  if (probe.kind === 'timeout') {
    return result('timeout', 'The provider did not answer within the timeout.');
  }
  if (probe.kind === 'network') {
    return result('provider_unavailable', 'Could not reach the provider. Check the network or the endpoint.');
  }
  // Includes a base URL with the wrong scheme, port or userinfo.
  if (probe.kind === 'invalid_url') {
    return result('provider_unavailable', 'The endpoint must be an https URL on port 443.');
  }

  const status = probe.status;
  if (status >= 200 && status < 300) return result('connected', 'The provider accepted the request.');
  if (status === 401 || status === 403) return result('invalid_credentials', 'The provider rejected the API key.');
  if (status === 429) return result('rate_limited', 'The provider is rate limiting this key. Try again shortly.');
  if (status >= 300 && status < 400) {
    // No redirects are followed, by design: a redirect is how a checked destination
    // becomes an unchecked one.
    return result('provider_unavailable', 'The provider answered with a redirect, which this app does not follow.');
  }
  if (status >= 500) return result('provider_unavailable', `The provider reported a server error (${status}).`);
  if (status === 404) return result('provider_unavailable', 'The model or endpoint was not found.');
  if (status === 400 || status === 422) {
    // The model id is the usual cause of a 400 here, and saying so is more useful than
    // replaying a provider body that may quote the request.
    return result('provider_unavailable', `The provider rejected the request (${status}). Check the model id.`);
  }
  return result('provider_unavailable', `The provider answered with status ${status}.`);
}

/**
 * Validate an OpenAI-compatible base URL and build the completions endpoint.
 * Returns `{ url }` or `{ error }`, and never a URL it has not checked.
 */
function endpointError(parsed) {
  if (parsed.username || parsed.password) return 'The base URL must not contain credentials.';
  if (parsed.hash) return 'The base URL must not contain a fragment.';
  if (parsed.protocol === 'http:' && ['localhost', '127.0.0.1'].includes(parsed.hostname)) {
    return '';
  }
  if (parsed.protocol !== 'https:') return 'Use HTTPS or an HTTP loopback address.';
  if (parsed.port && Number(parsed.port) !== ALLOWED_PORT) return 'The base URL must use port 443.';
  return '';
}

function compatibleEndpoint(baseUrl, route = 'chat/completions') {
  let parsed;
  try {
    parsed = new URL(baseUrl);
  } catch {
    return { error: 'The base URL is not a valid URL.' };
  }
  const error = endpointError(parsed);
  if (error) return { error };
  // Query strings are dropped rather than carried: this builder decides the path.
  const path = parsed.pathname.replace(/\/+$/, '');
  return { url: `${parsed.origin}${path}/${route}` };
}

async function transcribe({ baseUrl, model, apiKey, timeoutSeconds, language = 'en' }, bytes, mime, options = {}) {
  const endpoint = compatibleEndpoint(baseUrl, 'audio/transcriptions');
  if (endpoint.error || !model || !apiKey || !keyIsHeaderSafe(apiKey)) {
    return result('not_configured', 'Configure an Audio endpoint, model and key in Providers.');
  }
  if (!(bytes instanceof Uint8Array) || !bytes.length || bytes.length > MAX_AUDIO_BYTES
      || !['audio/webm', 'audio/wav'].includes(mime)) {
    return result('provider_unavailable', 'The recording is empty, too large, or uses an unsupported format.');
  }
  const boundary = randomUUID();
  const extension = mime === 'audio/wav' ? 'wav' : 'webm';
  const languagePart = ['en', 'hi'].includes(language)
    ? `--${boundary}\r\nContent-Disposition: form-data; name="language"\r\n\r\n${language}\r\n`
    : '';
  const body = Buffer.concat([
    Buffer.from(`--${boundary}\r\nContent-Disposition: form-data; name="model"\r\n\r\n${model}\r\n`
      + languagePart
      + `--${boundary}\r\nContent-Disposition: form-data; name="file"; filename="utterance.${extension}"\r\n`
      + `Content-Type: ${mime}\r\n\r\n`),
    bytes,
    Buffer.from(`\r\n--${boundary}--\r\n`),
  ]);
  const reply = await post(endpoint.url, {
    authorization: `Bearer ${apiKey}`, 'content-type': `multipart/form-data; boundary=${boundary}`,
  }, body, timeoutSeconds, options.request);
  const verdict = classify(reply);
  if (verdict.state !== 'connected') return verdict;
  let text;
  try { text = JSON.parse(reply.body)?.text; } catch { /* malformed reply */ }
  if (typeof text !== 'string' || !text.trim() || text.length > MAX_BODY) {
    return result('provider_unavailable', 'The audio provider returned no usable transcript.');
  }
  if (carriesCredential(text, apiKey)) {
    return result(
      'provider_unavailable',
      'The audio provider returned the API key in its transcript, so it was refused.',
    );
  }
  return { ...verdict, transcript: text.trim() };
}

/**
 * Ask the provider to accept one minimal request.
 *
 * @param {{provider:string, model:string, baseUrl:string, apiKey:string, timeoutSeconds:number}} config
 * @param {{request?:Function}} [options]
 * @returns {Promise<{state:string, text:string, detail:string}>}
 */
async function test(config, options = {}) {
  const source = config && typeof config === 'object' ? config : {};
  const provider = String(source.provider || '').trim();
  const model = String(source.model || '').trim();
  const baseUrl = String(source.baseUrl || '').trim();
  const apiKey = String(source.apiKey || '').trim();
  const requestImpl = options && options.request;

  const spec = specFor(provider, source.purpose);
  if (!spec) return result('not_configured', 'Choose a provider first.');
  if (!spec.implemented) {
    return result('provider_unavailable', spec.unavailableReason || 'This provider is not implemented.');
  }

  // No key, no call. This is both the honest state and the one that stops a
  // half-configured provider from ever reaching the network. Checked before the model
  // so a missing credential is always what the header reports, whatever else is blank.
  if (needsKey(spec, provider, baseUrl) && !apiKey) {
    return result('missing_key', 'No API key is stored for this provider.');
  }
  if (apiKey && !keyIsHeaderSafe(apiKey)) {
    return result('not_configured', 'The stored API key contains characters that cannot be sent in a header.');
  }

  const chosen = model || spec.defaultModel;
  if (!chosen) return result('not_configured', 'Choose a model first.');
  if (provider === 'openai_compatible_stt') {
    return result('not_configured', 'Save the Audio settings and record a short utterance to test transcription.');
  }

  let probe;
  if (provider === 'anthropic') {
    probe = await post(
      'https://api.anthropic.com/v1/messages',
      { 'x-api-key': apiKey, 'anthropic-version': '2023-06-01' },
      { model: chosen, max_tokens: 1, messages: [{ role: 'user', content: 'ping' }] },
      source.timeoutSeconds,
      requestImpl,
    );
  } else if (provider === 'openai') {
    probe = await post(
      'https://api.openai.com/v1/chat/completions',
      { authorization: `Bearer ${apiKey}` },
      { model: chosen, max_tokens: 1, messages: [{ role: 'user', content: 'ping' }] },
      source.timeoutSeconds,
      requestImpl,
    );
  } else if (provider === 'gemini') {
    const url = 'https://generativelanguage.googleapis.com/v1beta/models/'
      + `${encodeURIComponent(chosen)}:generateContent?key=${encodeURIComponent(apiKey)}`;
    probe = await post(
      url,
      {},
      { contents: [{ parts: [{ text: 'ping' }] }], generationConfig: { maxOutputTokens: 1 } },
      source.timeoutSeconds,
      requestImpl,
    );
  } else if (provider === 'openai_compatible') {
    if (!baseUrl) return result('not_configured', 'Enter the endpoint base URL.');
    const endpoint = compatibleEndpoint(baseUrl);
    if (endpoint.error) return result('provider_unavailable', endpoint.error);
    probe = await post(
      endpoint.url,
      compatibleHeaders(apiKey),
      { model: chosen, max_tokens: 1, stream: false, messages: [{ role: 'user', content: 'ping' }] },
      source.timeoutSeconds,
      requestImpl,
    );
  } else {
    // Unreachable while SPECS.implemented and this table agree. A provider marked
    // implemented without a request shape must fail loudly, not silently.
    return result('provider_unavailable', 'This provider is not implemented.');
  }

  return classify(probe);
}

/**
 * The two answer shapes the planner asks for. Declared once here and rendered into each
 * provider's own schema dialect below, so all four adapters ask for the same document.
 *
 * `additionalProperties: false` matters: it stops a model from smuggling extra keys into
 * the payload, which keeps the downstream validator's job exactly one shape.
 */
const SCHEMAS = {
  plan: {
    type: 'object',
    properties: {
      actions: {
        type: 'array',
        items: {
          type: 'object',
          properties: {
            type: { type: 'string' },
            parameters: { type: 'object' },
          },
          required: ['type'],
          additionalProperties: false,
        },
      },
      notes: { type: 'array', items: { type: 'string' } },
    },
    required: ['actions'],
    additionalProperties: false,
  },
  diagnose: {
    type: 'object',
    properties: {
      finding: { type: 'string' },
      likely_cause: { type: 'string' },
      fixes: { type: 'array', items: { type: 'string' } },
      confidence: { type: 'string', enum: ['low', 'medium', 'high'] },
      unanswered: { type: 'string' },
    },
    required: ['finding'],
    additionalProperties: false,
  },
};

/** Gemini spells a subset of JSON Schema differently and rejects the rest. */
function geminiSchema(schema) {
  if (Array.isArray(schema)) return schema.map(geminiSchema);
  if (!schema || typeof schema !== 'object') return schema;
  const out = {};
  for (const [key, value] of Object.entries(schema)) {
    if (key === 'additionalProperties') continue;
    out[key] = key === 'properties' || key === 'items' ? geminiSchema(value) : value;
  }
  return out;
}

/**
 * Shallow validation of the parsed answer — shape only.
 *
 * This is deliberately not the authority check. It answers "did the model produce the
 * document we asked for", never "is this action allowed". Everything that decides
 * permission, risk or device scope lives in Python, on the other side of the bridge.
 */
function shapeError(purpose, content) {
  if (!content || typeof content !== 'object' || Array.isArray(content)) {
    return 'The model did not return a JSON object.';
  }
  if (purpose === 'diagnose') {
    if (typeof content.finding !== 'string') return 'The model did not return a finding.';
    return '';
  }
  if (!Array.isArray(content.actions)) return 'The model did not return a list of actions.';
  for (const entry of content.actions) {
    if (!entry || typeof entry !== 'object' || Array.isArray(entry)) {
      return 'The model returned an action that is not an object.';
    }
    if (typeof entry.type !== 'string' || !entry.type.trim()) {
      return 'The model returned an action with no type.';
    }
    if (entry.parameters !== undefined
      && (typeof entry.parameters !== 'object' || entry.parameters === null
        || Array.isArray(entry.parameters))) {
      return 'The model returned action parameters that are not an object.';
    }
  }
  return '';
}

/** Read the text payload out of each provider's success envelope. */
const EXTRACT = {
  anthropic(body) {
    const blocks = body && Array.isArray(body.content) ? body.content : [];
    const tool = blocks.find((block) => block && block.type === 'tool_use');
    if (tool && tool.input && typeof tool.input === 'object') return JSON.stringify(tool.input);
    // A provider that ignored `tool_choice` may answer in prose; try the text block as
    // JSON rather than discarding a possibly-correct plan.
    const text = blocks.find((block) => block && block.type === 'text');
    return text && typeof text.text === 'string' ? text.text : '';
  },
  openai(body) {
    const choice = body && Array.isArray(body.choices) ? body.choices[0] : null;
    const message = choice && choice.message;
    return message && typeof message.content === 'string' ? message.content : '';
  },
  gemini(body) {
    const candidates = body && Array.isArray(body.candidates) ? body.candidates : [];
    const parts = candidates[0] && candidates[0].content && candidates[0].content.parts;
    if (!Array.isArray(parts)) return '';
    return parts
      .map((part) => (part && typeof part.text === 'string' ? part.text : ''))
      .join('');
  },
};

/**
 * Parse a model's text into the object we asked for.
 * Models routinely wrap JSON in a ```json fence despite being told not to.
 */
function parseAnswer(text) {
  const trimmed = String(text || '').trim();
  if (!trimmed) return { error: 'The model returned an empty answer.' };
  const candidates = [trimmed];
  const fenced = trimmed.match(/```(?:json)?\s*([\s\S]*?)```/i);
  if (fenced) candidates.push(fenced[1].trim());
  const firstBrace = trimmed.indexOf('{');
  const lastBrace = trimmed.lastIndexOf('}');
  if (firstBrace >= 0 && lastBrace > firstBrace) {
    candidates.push(trimmed.slice(firstBrace, lastBrace + 1));
  }
  for (const candidate of candidates) {
    try {
      return { value: JSON.parse(candidate) };
    } catch {
      /* try the next extraction */
    }
  }
  return { error: 'The model did not return valid JSON.' };
}

function generationTimeout(value) {
  const seconds = Number(value);
  if (!Number.isFinite(seconds)) return GENERATION_TIMEOUT_S;
  return Math.min(Math.max(seconds, MIN_TIMEOUT_S), MAX_TIMEOUT_S);
}

function clampMaxTokens(value) {
  const tokens = Number(value);
  if (!Number.isFinite(tokens)) return DEFAULT_MAX_TOKENS;
  return Math.min(Math.max(Math.round(tokens), MIN_MAX_TOKENS), MAX_MAX_TOKENS);
}

function generationResult(state, detail, content) {
  const out = result(state, detail);
  // `content` is present only when the call actually produced a usable answer. A caller
  // that reads `content` without checking `state` gets `undefined`, not an empty plan.
  if (state === 'ok') out.content = content;
  return out;
}

/**
 * Ask the configured provider for one structured answer.
 *
 * @param {{provider:string, model:string, baseUrl:string, apiKey:string,
 *          timeoutSeconds:number, maxTokens:number}} config
 * @param {{purpose:'plan'|'diagnose', system:string, user:string}} request
 * @param {{request?:Function}} [options]  https.request-shaped, injected by tests
 * @returns {Promise<{state:string, text:string, detail:string, content?:object}>}
 */
async function generate(config, request, options = {}) {
  const source = config && typeof config === 'object' ? config : {};
  const want = request && typeof request === 'object' ? request : {};
  const provider = String(source.provider || '').trim();
  const model = String(source.model || '').trim();
  const baseUrl = String(source.baseUrl || '').trim();
  const apiKey = String(source.apiKey || '').trim();
  const requestImpl = options && options.request;

  const spec = specFor(provider, source.purpose);
  if (!spec) return generationResult('not_configured', 'Choose a provider first.');
  if (!spec.implemented) {
    return generationResult(
      'provider_unavailable',
      spec.unavailableReason || 'This provider is not implemented.',
    );
  }

  const purpose = want.purpose === 'diagnose' ? 'diagnose' : 'plan';
  const system = String(want.system || '');
  const user = String(want.user || '');
  if (!user.trim()) return generationResult('not_configured', 'There is nothing to ask the model.');
  if (system.length > MAX_PROMPT_CHARS || user.length > MAX_PROMPT_CHARS) {
    return generationResult('not_configured', 'The prompt is too large to send.');
  }

  // Same rule as the probe, and for the same reason: no key, no call. Checked before the
  // model so a missing credential is always what the UI reports.
  if (needsKey(spec, provider, baseUrl) && !apiKey) {
    return generationResult('missing_key', 'No API key is stored for this provider.');
  }
  if (apiKey && !keyIsHeaderSafe(apiKey)) {
    return generationResult(
      'not_configured',
      'The stored API key contains characters that cannot be sent in a header.',
    );
  }

  const chosen = model || spec.defaultModel;
  if (!chosen) return generationResult('not_configured', 'Choose a model first.');

  const schema = SCHEMAS[purpose];
  const maxTokens = clampMaxTokens(source.maxTokens);
  const timeoutSeconds = generationTimeout(source.timeoutSeconds);
  const systemText = system
    + '\n\nAnswer with a single JSON object that matches the required schema,'
    + ' and nothing else.';

  let probe;
  if (provider === 'anthropic') {
    probe = await post(
      'https://api.anthropic.com/v1/messages',
      { 'x-api-key': apiKey, 'anthropic-version': '2023-06-01' },
      {
        model: chosen,
        max_tokens: maxTokens,
        system: systemText,
        messages: [{ role: 'user', content: user }],
        tools: [{
          name: purpose === 'diagnose' ? 'diagnose' : 'propose_plan',
          description: 'Return the structured answer.',
          input_schema: schema,
        }],
        tool_choice: {
          type: 'tool',
          name: purpose === 'diagnose' ? 'diagnose' : 'propose_plan',
        },
      },
      timeoutSeconds,
      requestImpl,
      MAX_GENERATION_BODY,
    );
  } else if (provider === 'openai') {
    probe = await post(
      'https://api.openai.com/v1/chat/completions',
      { authorization: `Bearer ${apiKey}` },
      {
        model: chosen,
        max_tokens: maxTokens,
        messages: [
          { role: 'system', content: systemText },
          { role: 'user', content: user },
        ],
        response_format: {
          type: 'json_schema',
          json_schema: { name: 'actionmesh_answer', strict: true, schema },
        },
      },
      timeoutSeconds,
      requestImpl,
      MAX_GENERATION_BODY,
    );
  } else if (provider === 'gemini') {
    const url = 'https://generativelanguage.googleapis.com/v1beta/models/'
      + `${encodeURIComponent(chosen)}:generateContent?key=${encodeURIComponent(apiKey)}`;
    probe = await post(
      url,
      {},
      {
        systemInstruction: { parts: [{ text: systemText }] },
        contents: [{ role: 'user', parts: [{ text: user }] }],
        generationConfig: {
          maxOutputTokens: maxTokens,
          responseMimeType: 'application/json',
          responseSchema: geminiSchema(schema),
        },
      },
      timeoutSeconds,
      requestImpl,
      MAX_GENERATION_BODY,
    );
  } else if (provider === 'openai_compatible') {
    if (!baseUrl) return generationResult('not_configured', 'Enter the endpoint base URL.');
    const endpoint = compatibleEndpoint(baseUrl);
    if (endpoint.error) return generationResult('provider_unavailable', endpoint.error);
    const body = {
      model: chosen,
      max_tokens: maxTokens,
      messages: [
        { role: 'system', content: systemText + '\nJSON Schema: ' + JSON.stringify(schema) },
        { role: 'user', content: user },
      ],
      response_format: { type: 'json_object' },
      stream: false,
    };
    probe = await post(
      endpoint.url,
      compatibleHeaders(apiKey),
      body,
      timeoutSeconds,
      requestImpl,
      MAX_GENERATION_BODY,
    );
    // Some OpenAI-compatible servers (this build of LM Studio among them) accept only
    // `json_schema` or `text` for response_format and answer 400 to `json_object`. The
    // JSON schema is already in the system prompt, so a plain-text request is still
    // schema-directed and the extractor parses the same object; only the server's
    // strict-enforcement hint is lost. Retry once, only for that specific rejection.
    if (probe.kind === 'response' && probe.status === 400) {
      probe = await post(
        endpoint.url,
        compatibleHeaders(apiKey),
        { ...body, response_format: { type: 'text' } },
        timeoutSeconds,
        requestImpl,
        MAX_GENERATION_BODY,
      );
    }
  } else {
    return generationResult('provider_unavailable', 'This provider is not implemented.');
  }

  if (probe.kind !== 'response') {
    // The transport failed; reuse the same classification as the probe so the UI has one
    // vocabulary for "timeout" and "unreachable" whether it was testing or planning.
    const verdict = classify(probe);
    return generationResult(verdict.state, verdict.detail);
  }

  const status = probe.status;
  if (status < 200 || status >= 300) {
    const verdict = classify(probe);
    // 2xx is the only status whose body is read. An error body can echo the request, so
    // its text is discarded and only the status-derived sentence is surfaced.
    return generationResult(verdict.state, verdict.detail);
  }

  const extractor = provider === 'gemini'
    ? EXTRACT.gemini
    // An OpenAI-compatible server answers the OpenAI chat envelope, so it reads with the
    // same extractor — the difference between the two is the endpoint and the schema
    // dialing, not the answer shape.
    : provider === 'openai_compatible'
      ? EXTRACT.openai
      : EXTRACT[provider];
  if (typeof extractor !== 'function') {
    return generationResult('provider_unavailable', 'This provider is not implemented.');
  }

  let envelope;
  try {
    envelope = JSON.parse(probe.body);
  } catch {
    return generationResult('malformed', 'The provider returned a body that was not JSON.');
  }

  const answer = parseAnswer(extractor(envelope));
  if (answer.error) return generationResult('malformed', answer.error);
  const shape = shapeError(purpose, answer.value);
  if (shape) return generationResult('malformed', shape);
  // Last check before the answer leaves this process: if the provider echoed the
  // credential anywhere in it, the answer is not returned at all. Refusing the whole
  // response keeps the bytes that *are* returned identical to what was received.
  if (carriesCredential(answer.value, apiKey)) {
    return generationResult(
      'provider_unavailable',
      'The provider returned the API key in its answer, so the answer was refused '
        + 'before it left the app. Nothing was shown or acted on.',
    );
  }

  const usage = usageFrom(provider, envelope);
  const settled = generationResult('ok', '', answer.value);
  // Present only when the provider actually reported a count. A caller that budgets
  // tokens reads `null` as unknown rather than as zero free calls.
  settled.usage = usage;
  return settled;
}

/**
 * Test seam: run `test()` with an injected request function.
 *
 * Accepts either `_withRequest(config, requestImpl)` or the older
 * `_withRequest(requestImpl, config)` order, so a caller cannot silently get the
 * arguments the wrong way round.
 */
function _withRequest(first, second) {
  if (typeof first === 'function') return test(second, { request: first });
  return test(first, { request: second });
}

module.exports = {
  SPECS,
  MEDIA_SPECS,
  publicSpecs,
  specFor,
  test,
  generate,
  transcribe,
  listModels,
  _withRequest,
  STATE_TEXT,
  MAX_BODY,
  MAX_GENERATION_BODY,
  DEFAULT_TIMEOUT_S,
  GENERATION_TIMEOUT_S,
  compatibleEndpoint,
  needsKey,
  isLoopbackBaseUrl,
};
