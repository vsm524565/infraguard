// Domain setup Save client and the configured-domains read.
// Both routes are served by the authenticated panel process itself (master/panel/app.py,
// domain_writes.py), not by the operator socket. They exist only there: the read-only
// harness and the ?fixture preview answer "not available" and never show Save.

import { csrfHeaders, safeText } from './domain-setup-client.js';

export const SAVE_PATH = '/api/v1/panel/domains/setup/save';
export const STATE_PATH = '/api/v1/panel/domains/setup/state';
const MAX_REVISION = 999999999;
const MAX_DOMAINS = 500;
const DOMAIN_RE = /^[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?\.com$/;
const STEPS = ['domain', 'schedules', 'notifications', 'review'];

// 24 URL-safe characters from 18 random bytes; matches the backend's 16-64 [A-Za-z0-9_-].
export function newRequestId() {
  const bytes = new Uint8Array(18);
  crypto.getRandomValues(bytes);
  return btoa(String.fromCharCode(...bytes)).replace(/\+/g, '-').replace(/\//g, '_');
}

// The exact body for one save attempt. Built once and resent byte for byte on retries.
export function saveBody(requestId, baseRevision, draftJson) {
  return `{"request_id":${JSON.stringify(requestId)},"expected_revision":${baseRevision},"draft":${draftJson}}`;
}

const isRevision = v => Number.isInteger(v) && v >= 0 && v <= MAX_REVISION;

// Outcome kinds for state(): 'state' {saving, revision, domains}, 'unavailable'
// {status, code, message} (no such route, disabled by an error, or fixture mode),
// 'network'.
function readState(status, body) {
  if (status === 200 && body && body.api_version === '1' && typeof body.saving === 'boolean') {
    if (!body.saving) return { kind: 'state', saving: false, revision: null, domains: [] };
    if (isRevision(body.revision) && Array.isArray(body.domains)) {
      const domains = body.domains.filter(d => typeof d === 'string' && DOMAIN_RE.test(d)).slice(0, MAX_DOMAINS);
      return { kind: 'state', saving: true, revision: body.revision, domains };
    }
  }
  const err = body && body.error;
  return {
    kind: 'unavailable', status,
    code: err && typeof err.code === 'string' ? safeText(err.code) : 'invalid_answer',
    message: err && typeof err.message === 'string' ? safeText(err.message) : 'The panel answer was not understood.'
  };
}

// Outcome kinds for save(): 'saved' / 'duplicate' {domain, revision}, 'refused'
// {status, code, message, errors, currentRevision}, 'network', 'invalid' {status}.
function readSave(status, body) {
  const save = body && body.api_version === '1' && body.save && typeof body.save === 'object' ? body.save : null;
  if (status === 200 && save && (save.status === 'saved' || save.status === 'duplicate')
      && typeof save.domain === 'string' && isRevision(save.revision)) {
    return { kind: save.status, domain: safeText(save.domain), revision: save.revision };
  }
  const err = body && body.error;
  if (!err || typeof err.code !== 'string' || typeof err.message !== 'string') return { kind: 'invalid', status };
  const errors = {};
  for (const step of STEPS) {
    const list = save && save.errors && Array.isArray(save.errors[step]) ? save.errors[step] : [];
    errors[step] = list.slice(0, 20).map(safeText);
  }
  return {
    kind: 'refused', status, code: safeText(err.code), message: safeText(err.message), errors,
    currentRevision: save && isRevision(save.current_revision) ? save.current_revision : null
  };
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

export function createSetupSaveClient({ fixture = false, baseUrl = '' } = {}) {
  if (fixture) {
    const off = { kind: 'unavailable', status: 0, code: 'fixture', message: 'Saving is not available in the fixture preview.' };
    return {
      isFixtureMode: true,
      async state() { return off; },
      async save() { return { kind: 'refused', status: 0, code: 'fixture', message: off.message, errors: {}, currentRevision: null }; }
    };
  }
  return {
    isFixtureMode: false,
    state(signal) {
      return exchange(`${baseUrl}${STATE_PATH}`, { method: 'GET', headers: { Accept: 'application/json' }, signal }, readState);
    },
    // Deliberately not abortable: leaving the page must not turn a write into an unknown.
    save(body) {
      return exchange(`${baseUrl}${SAVE_PATH}`, {
        method: 'POST',
        headers: { Accept: 'application/json', 'Content-Type': 'application/json', ...csrfHeaders() },
        body
      }, readSave);
    }
  };
}
