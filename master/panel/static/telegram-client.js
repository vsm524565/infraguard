// Telegram settings client (Operator API, served through the panel gateway):
//   GET  /api/v1/operator/alerting/telegram
//   POST /api/v1/operator/alerting/telegram/{credentials,enabled,test}
// The bot token is write-only: it is sent once in a POST body and never read back, shown,
// stored or put in a URL. Answers are validated here against the gateway's exact shapes;
// only allowlisted fields are kept and no server text is displayed (messages come from codes).

import { csrfHeaders } from './domain-setup-client.js';

export const TELEGRAM_PATH = '/api/v1/operator/alerting/telegram';
export const TOKEN_RE = /^[0-9]{5,15}:[A-Za-z0-9_-]{30,64}$/;
export const CHAT_RE = /^-?[0-9]{1,20}$/;
export const NAME_RE = /^[ -!#-~]{1,64}$/;
const MASKED_RE = /^\*\*\*(?:[0-9]{4})?$/;
const CODE_RE = /^[a-z_]{1,40}$/;
const CREDENTIAL_STATES = new Set(['configured', 'unset', 'unavailable']);
const TEST_STATES = new Set(['queued', 'sent', 'failed', 'expired', 'superseded']);
const MAX_REVISION = 999999999;
const isRevision = v => Number.isInteger(v) && v >= 0 && v <= MAX_REVISION;
const isTime = v => typeof v === 'number' && Number.isFinite(v) && v >= 0;

export function readCredentials(value) {
  if (!value || typeof value !== 'object' || !CREDENTIAL_STATES.has(value.state)) return null;
  const revision = value.revision === null ? null : (isRevision(value.revision) ? value.revision : undefined);
  const enabled = value.enabled === null || typeof value.enabled === 'boolean' ? value.enabled : undefined;
  const masked = value.masked === null ? null : (typeof value.masked === 'string' && MASKED_RE.test(value.masked) ? value.masked : undefined);
  if (revision === undefined || enabled === undefined || masked === undefined) return null;
  return { state: value.state, revision, enabled, masked };
}

export function readTest(value, queued = false) {
  if (!value || typeof value !== 'object' || typeof value.id !== 'string' || !/^[0-9a-f]{32}$/.test(value.id)
      || !TEST_STATES.has(value.state) || !isRevision(value.revision) || !isTime(value.requested_at)) return null;
  const test = { id: value.id, state: value.state, revision: value.revision, requestedAt: value.requested_at, code: null, finishedAt: null };
  if (queued) return test;
  if (value.code !== null && !(typeof value.code === 'string' && CODE_RE.test(value.code))) return null;
  if (value.finished_at !== null && !isTime(value.finished_at)) return null;
  return { ...test, code: value.code, finishedAt: value.finished_at };
}

// 'state' {credentials, test} | 'unavailable' {status, code}
export function readState(status, body) {
  if (status === 200 && body && body.api_version === '1' && body.telegram && typeof body.telegram === 'object') {
    const credentials = readCredentials(body.telegram.credentials);
    const test = body.telegram.test === null ? null : readTest(body.telegram.test);
    if (credentials && (body.telegram.test === null || test)) return { kind: 'state', credentials, test };
  }
  const code = body && body.error && typeof body.error.code === 'string' && CODE_RE.test(body.error.code)
    ? body.error.code : 'invalid_answer';
  return { kind: 'unavailable', status, code };
}

// 'ok' {credentials, changed, audit} | 'queued' {test, audit} | 'refused' {status, code, revision,
// backlog, retryAfter} | 'invalid' {status}
export function readAction(status, body, action) {
  if (body && body.api_version === '1' && !body.error) {
    if (action === 'test' && status === 202 && (body.audit === 'recorded' || body.audit === 'incomplete')) {
      const test = readTest(body.test, true);
      if (test) return { kind: 'queued', test, audit: body.audit };
    }
    if (action !== 'test' && status === 200 && typeof body.changed === 'boolean'
        && (body.audit === 'recorded' || body.audit === 'incomplete')) {
      const credentials = readCredentials(body.credentials);
      if (credentials) return { kind: 'ok', credentials, changed: body.changed, audit: body.audit };
    }
    return { kind: 'invalid', status };
  }
  const error = body && body.error;
  if (!error || typeof error.code !== 'string' || !CODE_RE.test(error.code)) return { kind: 'invalid', status };
  const extra = name => (isRevision(body[name]) ? body[name] : null);
  return { kind: 'refused', status, code: error.code, revision: extra('revision'), backlog: extra('backlog'), retryAfter: extra('retry_after') };
}

async function exchange(url, init, read) {
  let response;
  try {
    response = await fetch(url, { mode: 'same-origin', credentials: 'same-origin', cache: 'no-store', redirect: 'error', ...init });
  } catch (err) {
    if (err && err.name === 'AbortError') throw err;
    return { kind: 'network' };
  }
  let body = null;
  try {
    body = await response.json();
  } catch (err) {
    if (err && err.name === 'AbortError') throw err;
  }
  return read(response.status, body);
}

export function createTelegramClient({ fixture = false, baseUrl = '' } = {}) {
  if (fixture) {
    return {
      isFixtureMode: true,
      async read() { return { kind: 'unavailable', status: 0, code: 'fixture' }; },
      async post() { return { kind: 'refused', status: 0, code: 'fixture', revision: null, backlog: null, retryAfter: null }; }
    };
  }
  return {
    isFixtureMode: false,
    read(signal) {
      return exchange(`${baseUrl}${TELEGRAM_PATH}`, { method: 'GET', headers: { Accept: 'application/json' }, signal }, readState);
    },
    // Deliberately not abortable: leaving the page must not turn a write into an unknown.
    // `body` is the exact JSON text; the caller drops its own copy of any secret before awaiting.
    post(action, body) {
      return exchange(`${baseUrl}${TELEGRAM_PATH}/${action}`, {
        method: 'POST',
        headers: { Accept: 'application/json', 'Content-Type': 'application/json', ...csrfHeaders() },
        body
      }, (status, answer) => readAction(status, answer, action));
    }
  };
}
