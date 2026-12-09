// Inventory import client (aaPanel pilot): preview and selected bulk add.
// Both routes are served by the authenticated panel process (master/panel/domain_import_api.py),
// like the domain save: they exist only there, so the fixture preview answers "not available".
// The inventory is pasted by the person; nothing is discovered or looked up from here.

import { csrfHeaders, safeText } from './domain-setup-client.js';

export const PREVIEW_PATH = '/api/v1/panel/domains/import/preview';
export const ADD_PATH = '/api/v1/panel/domains/import/add';
export const MAX_INVENTORY_BYTES = 65536;
export const MAX_SELECTED = 100;
const MAX_ITEMS = 400;
const MAX_REVISION = 999999999;
const CODE_RE = /^[a-z_]{1,40}$/;
const DOMAIN_RE = /^[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?\.com$/;
const HOST_RE = /^[a-z0-9.-]{1,253}$/;
const ITEM_STATUSES = new Set(['new', 'already_present', 'invalid', 'added']);
const isRevision = v => Number.isInteger(v) && v >= 0 && v <= MAX_REVISION;

// 24 URL-safe characters from 18 random bytes; matches the backend's 16-64 [A-Za-z0-9_-].
export function newRequestId() {
  const bytes = new Uint8Array(18);
  crypto.getRandomValues(bytes);
  return btoa(String.fromCharCode(...bytes)).replace(/\+/g, '-').replace(/\//g, '_');
}

export function previewBody(inventory) {
  return `{"inventory":${JSON.stringify(inventory)}}`;
}

// The exact body for one add attempt. Built once and resent byte for byte on retries.
export function addBody(requestId, inventory, selected) {
  return `{"request_id":${JSON.stringify(requestId)},"inventory":${JSON.stringify(inventory)},"selected":${JSON.stringify(selected)}}`;
}

function readItems(list) {
  if (!Array.isArray(list) || list.length > MAX_ITEMS) return null;
  const items = [];
  for (const item of list) {
    if (!item || typeof item !== 'object' || !ITEM_STATUSES.has(item.status)) return null;
    // An unknown selection comes back without a name.
    if (item.domain !== null && !(typeof item.domain === 'string' && HOST_RE.test(item.domain))) return null;
    items.push({
      domain: item.domain,
      includeWww: item.include_www === true,
      status: item.status,
      errors: Array.isArray(item.errors) ? item.errors.slice(0, 3).map(safeText) : []
    });
  }
  return items;
}

// 'preview' {items, counts, ignored, revision} | 'refused' {status, code, problems}
// | 'invalid' {status} (not the documented shape)
export function readPreview(status, body) {
  const data = body && body.api_version === '1' && body.import && typeof body.import === 'object' ? body.import : null;
  if (status === 200 && data && data.status === 'preview' && isRevision(data.revision)) {
    const items = readItems(data.items);
    if (items) {
      const counts = { new: 0, already_present: 0, invalid: 0 };
      for (const item of items) counts[item.status] += 1;
      return { kind: 'preview', items, counts, ignored: Number.isInteger(data.ignored_hostnames) ? data.ignored_hostnames : 0, revision: data.revision };
    }
  }
  return readRefusal(status, body, data);
}

// 'added' {status:'saved'|'duplicate'|'unchanged', items, revision} | 'refused' | 'invalid'
export function readAdd(status, body) {
  const data = body && body.api_version === '1' && body.import && typeof body.import === 'object' ? body.import : null;
  if (status === 200 && data && ['saved', 'duplicate', 'unchanged'].includes(data.status) && isRevision(data.revision)) {
    const items = readItems(data.items);
    if (items) return { kind: 'added', outcome: data.status, items, revision: data.revision };
  }
  return readRefusal(status, body, data);
}

function readRefusal(status, body, data) {
  const err = body && body.error;
  if (!err || typeof err.code !== 'string' || !CODE_RE.test(err.code)) return { kind: 'invalid', status };
  const problems = data && Array.isArray(data.problems) ? data.problems.slice(0, 20).map(safeText) : [];
  return { kind: 'refused', status, code: err.code, problems };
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

export function createImportClient({ fixture = false, baseUrl = '' } = {}) {
  if (fixture) {
    const off = { kind: 'refused', status: 0, code: 'fixture', problems: [] };
    return { isFixtureMode: true, async preview() { return off; }, async add() { return off; } };
  }
  const post = (path, body, read, signal) => exchange(`${baseUrl}${path}`, {
    method: 'POST',
    headers: { Accept: 'application/json', 'Content-Type': 'application/json', ...csrfHeaders() },
    body, signal
  }, read);
  return {
    isFixtureMode: false,
    preview(body, signal) { return post(PREVIEW_PATH, body, readPreview, signal); },
    // Deliberately not abortable: leaving the page must not turn a write into an unknown.
    add(body) { return post(ADD_PATH, body, readAdd); }
  };
}

export { DOMAIN_RE };
