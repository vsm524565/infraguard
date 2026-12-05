// Saved-domain notification preferences client (merged backend contract).
// GET and POST /api/v1/panel/domains/<domain>/notifications are served by the
// authenticated panel process (master/panel/app.py, domain_notifications_api.py).
// Full saved chat IDs and bot tokens are never returned by GET or echoed in errors.

import { STEPS, csrfHeaders, safeText } from './domain-setup-client.js';
import { newRequestId } from './domain-save-client.js';

export const NOTIFY_PREFIX = '/api/v1/panel/domains/';
export const NOTIFY_SUFFIX = '/notifications';
export const MAX_BODY_BYTES = 4096;
export const DOMAIN_RE = /^[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?\.com$/;
export const CHAT_ID_RE = /^-?[1-9][0-9]{0,19}$/;
export const MASKED_RE = /^\*\*\*(?:[0-9]{4})?$/;
export const FINAL_STATUSES = [400, 401, 403, 404, 409, 413, 415, 422];
export const BACKEND_STATUSES = [404, 409, 422];
export const CHECK_DOMAINS = 'An earlier try of this save was not confirmed and may have saved; reload settings or check Domains before starting a new save.';

const MAX_REVISION = 999999999;
const MAX_COUNT = 1e9;
const MAX_TIME = 1e11;
const EVIDENCES = new Set(['fresh', 'stale', 'missing', 'unreadable', 'invalid', 'future', 'unavailable']);
const ADOPTIONS = new Set(['current', 'pending', 'mismatch', 'held', 'unknown']);
const HOLDS = new Set(['alerting_disabled', 'silenced', 'preferences_unreadable']);
const DELIVERIES = new Set(['no_recent_failure', 'failing', 'config_error', 'disabled', 'not_applicable', 'unknown']);
const REASONS = new Set(['unreachable', 'rate_limited', 'server_error', 'chat_migrated', 'bad_request', 'unauthorized', 'forbidden', 'not_found', 'refused']);

export { newRequestId };

const isRev = (v, min = 0) => Number.isInteger(v) && v >= min && v <= MAX_REVISION;
const isCount = v => Number.isInteger(v) && v >= 0 && v <= MAX_COUNT;
const isTime = v => typeof v === 'number' && Number.isFinite(v) && v >= 0 && v <= MAX_TIME;

export function maskChatId(chatId) {
  const digits = String(chatId ?? '').trim().replace(/^-/, '');
  return digits.length >= 8 ? `***${digits.slice(-4)}` : '***';
}

export function fmtEpoch(sec) {
  if (!isTime(sec)) return '—';
  return new Date(sec * 1000).toISOString().replace('T', ' ').replace(/\.\d{3}Z$/, ' UTC');
}

export function seedNotifyDraft(loaded) {
  if (!loaded.configured) {
    return { mode: 'telegram', connection: 'default', action: 'global', chatId: '' };
  }
  return {
    mode: loaded.settings.mode === 'none' ? 'none' : 'telegram',
    connection: 'default',
    action: 'keep',
    chatId: ''
  };
}

export function cloneNotifyDraft(d) {
  return { mode: String(d.mode ?? 'telegram'), connection: 'default', action: String(d.action ?? 'keep'), chatId: String(d.chatId ?? '') };
}

// Exact settings object for POST /api/v1/panel/domains/<domain>/notifications.
export function settingsBody(draft) {
  const mode = draft.mode === 'none' ? 'none' : 'telegram';
  let destination;
  if (mode === 'none') {
    destination = { action: 'keep' };
  } else if (draft.action === 'replace') {
    destination = { action: 'replace', chat_id: String(draft.chatId ?? '').trim() };
  } else {
    destination = { action: draft.action === 'global' ? 'global' : 'keep' };
  }
  return { mode, connection: 'default', destination };
}

export function settingsJson(draft) {
  return JSON.stringify(settingsBody(draft));
}

// Built once per attempt and resent byte-for-byte on retries.
export function saveNotifyBody(requestId, expectedRevision, settingsJsonStr) {
  return `{"request_id":${JSON.stringify(requestId)},"expected_revision":${expectedRevision},"settings":${settingsJsonStr}}`;
}

// Never echoes typed input so an accidentally pasted bot token is never surfaced.
export function validateNotifyDraft(loaded, draft) {
  const errs = [];
  if (draft.mode !== 'none' && draft.mode !== 'telegram') errs.push('Mode must be Telegram or None.');
  if (draft.connection !== 'default') errs.push('Only the default bot connection is supported.');
  if (draft.mode === 'telegram') {
    if (!['keep', 'global', 'replace'].includes(draft.action)) errs.push('Choose a destination action.');
    else if (draft.action === 'keep' && !loaded.destinationConfigured) {
      errs.push('No destination is saved yet; choose Global Telegram chat or Replace with a custom chat ID.');
    } else if (draft.action === 'replace') {
      const id = String(draft.chatId ?? '').trim();
      if (!CHAT_ID_RE.test(id)) errs.push('Enter a numeric Telegram chat ID as digits (for example -1001234567890). Never enter a bot token.');
    }
  }
  return errs;
}

export function isKnownNoOp(loaded, draft) {
  if (!loaded.configured) return false;
  if (draft.mode !== loaded.settings.mode || draft.connection !== loaded.settings.connection) return false;
  if (draft.mode === 'none') return true;
  if (draft.action === 'keep') return true;
  if (draft.action === 'global' && loaded.destination.kind === 'global') return true;
  return false; // 'replace' cannot be compared against masked saved chat ID client-side
}

export function fmtDestinationSummary(kind, masked) {
  if (kind === 'global') return 'Global Telegram chat (Master alerting.conf)';
  if (kind === 'chat') return `Custom Telegram chat (${masked || '***'})`;
  return 'None saved';
}

export function proposedDestinationSummary(loaded, draft) {
  if (draft.mode === 'none') {
    return loaded.destinationConfigured
      ? `Retained (${fmtDestinationSummary(loaded.destination.kind, loaded.destination.masked)})`
      : 'None saved (kept)';
  }
  if (draft.action === 'keep') return fmtDestinationSummary(loaded.destination.kind, loaded.destination.masked);
  if (draft.action === 'global') return 'Global Telegram chat (Master alerting.conf)';
  const id = String(draft.chatId ?? '').trim();
  return CHAT_ID_RE.test(id) ? `Custom Telegram chat (${maskChatId(id)})` : 'Custom Telegram chat (invalid ID)';
}

function invalidRuntime(evidence = 'invalid') {
  return {
    integrated: true, evidence, generated_at: null, age_seconds: null, alerting_enabled: null,
    adoption: 'unknown', hold: null, adopted_revision: null, delivery: 'unknown',
    reason: null, failing_since: null, dropped_at: null, queued: null, earlier_queued: null
  };
}

function readRuntime(raw) {
  if (!raw || typeof raw !== 'object' || typeof raw.integrated !== 'boolean') return invalidRuntime('invalid');
  const ev = typeof raw.evidence === 'string' && EVIDENCES.has(raw.evidence) ? raw.evidence : null;
  const ad = typeof raw.adoption === 'string' && ADOPTIONS.has(raw.adoption) ? raw.adoption : null;
  const del = typeof raw.delivery === 'string' && DELIVERIES.has(raw.delivery) ? raw.delivery : null;
  if (!ev || !ad || !del) return invalidRuntime('invalid');
  const hold = raw.hold === null ? null : (typeof raw.hold === 'string' && HOLDS.has(raw.hold) ? raw.hold : undefined);
  const reason = raw.reason === null ? null : (typeof raw.reason === 'string' && REASONS.has(raw.reason) ? raw.reason : undefined);
  if (hold === undefined || reason === undefined) return invalidRuntime('invalid');
  const gen = raw.generated_at === null ? null : (isTime(raw.generated_at) ? raw.generated_at : undefined);
  const age = raw.age_seconds === null ? null : (isCount(raw.age_seconds) ? raw.age_seconds : undefined);
  const enabled = raw.alerting_enabled === null ? null : (typeof raw.alerting_enabled === 'boolean' ? raw.alerting_enabled : undefined);
  const adoptedRev = raw.adopted_revision === null ? null : (isRev(raw.adopted_revision, 1) ? raw.adopted_revision : undefined);
  const failingSince = raw.failing_since === null ? null : (isTime(raw.failing_since) ? raw.failing_since : undefined);
  const droppedAt = raw.dropped_at === null ? null : (isTime(raw.dropped_at) ? raw.dropped_at : undefined);
  const queued = raw.queued === null ? null : (isCount(raw.queued) ? raw.queued : undefined);
  const earlierQueued = raw.earlier_queued === null ? null : (isCount(raw.earlier_queued) ? raw.earlier_queued : undefined);
  if ([gen, age, enabled, adoptedRev, failingSince, droppedAt, queued, earlierQueued].includes(undefined)) {
    return invalidRuntime('invalid');
  }
  if (ev !== 'fresh') {
    return { ...invalidRuntime(ev), integrated: raw.integrated, generated_at: gen, age_seconds: age };
  }
  return {
    integrated: raw.integrated, evidence: ev, generated_at: gen, age_seconds: age,
    alerting_enabled: enabled, adoption: ad, hold, adopted_revision: adoptedRev,
    delivery: del, reason, failing_since: failingSince, dropped_at: droppedAt,
    queued, earlier_queued: earlierQueued
  };
}

function readGet(status, body) {
  if (status === 200 && body && body.api_version === '1'
      && typeof body.domain === 'string' && DOMAIN_RE.test(body.domain)
      && isRev(body.revision) && typeof body.configured === 'boolean'
      && typeof body.destination_configured === 'boolean'
      && body.settings && typeof body.settings === 'object'
      && body.destination && typeof body.destination === 'object'
      && body.capabilities && typeof body.capabilities === 'object') {
    const mode = body.settings.mode;
    const conn = body.settings.connection;
    const d = body.destination;
    const c = body.capabilities;
    const okMode = ['inherit', 'none', 'telegram'].includes(mode) && conn === 'default';
    const okDest = [null, 'global', 'chat'].includes(d.kind)
      && (d.masked === null || (typeof d.masked === 'string' && MASKED_RE.test(d.masked)))
      && typeof d.verified === 'boolean';
    const okCap = Array.isArray(c.modes) && Array.isArray(c.connections)
      && Array.isArray(c.destination_actions) && typeof c.delivery_test === 'boolean';
    if (okMode && okDest && okCap) {
      return {
        kind: 'settings',
        domain: body.domain,
        revision: body.revision,
        configured: body.configured,
        settings: { mode, connection: conn },
        destination: { kind: d.kind, masked: d.masked, verified: d.verified },
        destinationConfigured: body.destination_configured,
        capabilities: {
          modes: c.modes.filter(m => m === 'none' || m === 'telegram'),
          connections: c.connections.filter(x => x === 'default'),
          destinationActions: c.destination_actions.filter(a => ['keep', 'global', 'replace'].includes(a)),
          deliveryTest: c.delivery_test
        },
        runtime: readRuntime(body.runtime)
      };
    }
  }
  const err = body && body.error;
  if (err && typeof err.code === 'string' && typeof err.message === 'string') {
    return { kind: 'error', status, code: safeText(err.code), message: safeText(err.message) };
  }
  return { kind: 'invalid', status };
}

function readPost(status, body) {
  const save = body && body.api_version === '1' && body.save && typeof body.save === 'object' ? body.save : null;
  if (status === 200 && save && (save.status === 'saved' || save.status === 'duplicate')
      && typeof save.domain === 'string' && isRev(save.revision)) {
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
    currentRevision: save && isRev(save.current_revision) ? save.current_revision : null
  };
}

export function describeLoadError(domain, e, unresolved = false) {
  const extra = unresolved ? ` ${CHECK_DOMAINS} Your exact original retry request is preserved below.` : '';
  let title = 'Notification settings are unavailable';
  let detail = `${e.message || 'The saved notification settings could not be loaded.'}${extra}`;
  let cls = 'warn';
  let canRetry = false;
  if (e.kind === 'network') {
    cls = 'err'; canRetry = true; title = 'Could not reach the Master panel';
    detail = `Check your connection and retry loading notification settings.${extra}`;
  } else if (e.kind === 'invalid') {
    cls = 'err'; canRetry = true; title = `Unreadable notification response (HTTP ${e.status})`;
    detail = `The panel received an unexpected answer while loading notification settings.${extra}`;
  } else if (e.code === 'fixture') {
    title = 'Unavailable in fixture preview';
  } else if (e.status === 404 && e.code !== 'domain_missing') {
    title = 'Unavailable in read-only harness';
    detail = `Notification settings are not available from this page (read-only harness).${extra}`;
  } else if (e.status === 403 && e.code === 'saving_disabled') {
    title = 'Saving is disabled on this Master';
    detail = `An administrator must enable domain saving in the panel configuration before notification preferences can be managed.${extra}`;
  } else if (e.status === 404 && e.code === 'domain_missing') {
    title = `${domain} is not configured`;
    detail = `${domain} was not found in the saved domain configuration.${extra}`;
  } else if (e.status === 401) {
    cls = 'err'; title = 'Your panel session has ended'; detail = `Sign in again to view or save notification settings.${extra}`;
  } else if (e.status === 503) {
    cls = 'err'; canRetry = true;
    title = e.code === 'domains_unreadable' ? 'Saved domain configuration is unreadable' : 'Saved notification preferences are unreadable';
  }
  return { title, detail, cls, canRetry };
}

export function describeSaveResult(a) {
  const r = a && a.result;
  if (!r) return null;
  const retry = 'Retry save resends the exact same request, so the Master can never apply it twice.';
  const nothing = a.unresolved ? CHECK_DOMAINS : 'Nothing was saved.';
  let title; let detail; let cls = 'err'; let showReload = false; let showDomains = false;
  if (r.kind === 'network') {
    title = 'The panel did not receive an answer to the save.'; detail = `It may or may not have been saved. ${retry}`;
  } else if (r.kind === 'too_large') {
    title = 'The notification payload exceeds the 4 KiB limit and was not sent.'; detail = nothing;
  } else if (r.kind === 'invalid') {
    title = `The panel received a save answer it does not understand (HTTP ${r.status}).`; detail = `It may or may not have been saved. ${retry}`;
  } else if (r.status === 202) {
    cls = 'warn'; title = 'The Master may have saved these notification preferences but has not confirmed completion yet.'; detail = `${r.message} ${retry}`;
  } else if (r.code === 'busy') {
    cls = 'warn'; title = 'Another configuration save is in progress.'; detail = `Try again in a moment. ${retry}`;
  } else if (r.code === 'stale_revision') {
    cls = 'warn'; showReload = true;
    title = 'The saved notification preferences changed since this page was loaded.';
    detail = `Prepared at revision ${a.baseRevision}${r.currentRevision !== null ? `; current revision is ${r.currentRevision}` : ''}. Reload current settings and review again before saving. ${nothing}`;
  } else if (r.code === 'domain_missing') {
    cls = 'warn'; showDomains = true; title = r.message; detail = `This domain is no longer in the saved domain configuration. ${nothing}`;
  } else if (r.code === 'request_reused') {
    title = r.message; detail = `Review again to start a new save request. ${nothing}`;
  } else if (r.status === 401) {
    showDomains = a.unresolved; title = 'Your panel session has ended.';
    detail = a.unresolved
      ? 'An earlier try of this save was not confirmed and may have saved. Sign in again (a hard reload drops this draft and retry key), then check Domains before starting a new save.'
      : 'Sign in again. Reloading the panel loses this draft. Nothing was saved.';
  } else if (r.status === 403) {
    showDomains = a.unresolved; title = r.message;
    detail = r.code === 'saving_disabled' ? nothing
      : a.unresolved ? `Reloading the panel drops this draft and its retry key. ${nothing}` : 'Reload the panel and try again. Nothing was saved.';
  } else if (FINAL_STATUSES.includes(r.status)) {
    showDomains = a.unresolved; title = r.message; detail = `The request was refused. ${nothing}`;
  } else if (r.status === 503) {
    title = r.message; detail = `Retry when the Master is available. ${retry}`;
  } else {
    title = r.message; detail = `It may or may not have been saved. ${retry}`;
  }
  return { r, title, detail, cls, showReload, showDomains };
}

// Freshness at display time. The server's age_seconds is floored, so the true age at
// receipt is below age_seconds + 1. Elapsed time comes from a monotonic clock (ms) on this
// page, never from the browser's wall clock (it may be skewed from the Master's).
export const MAX_EVIDENCE_AGE = 120;

// The latest monotonic time at which `rt` (received at `receivedAtMs`) may still be shown as
// fresh, or null when it is not fresh to begin with.
export function freshUntil(rt, receivedAtMs) {
  if (!rt || rt.evidence !== 'fresh' || !isCount(rt.age_seconds) || !Number.isFinite(receivedAtMs)) return null;
  return receivedAtMs + (MAX_EVIDENCE_AGE - rt.age_seconds - 1) * 1000;
}

// The runtime as it may be displayed at `nowMs`. Fresh evidence ages; once it could be over
// MAX_EVIDENCE_AGE seconds old it becomes stale and every operational claim is withdrawn.
// Non-fresh evidence is returned unchanged: nothing is ever upgraded.
export function effectiveRuntime(rt, receivedAtMs, nowMs) {
  if (!rt || rt.evidence !== 'fresh') return rt;
  const until = freshUntil(rt, receivedAtMs);
  const elapsed = nowMs - receivedAtMs;
  if (until === null || !Number.isFinite(nowMs) || elapsed < 0 || nowMs > until) {
    const age = isCount(rt.age_seconds) && Number.isFinite(elapsed) && elapsed >= 0
      ? rt.age_seconds + Math.floor(elapsed / 1000) : null;
    return { ...invalidRuntime('stale'), integrated: rt.integrated, generated_at: rt.generated_at, age_seconds: age, expired: true };
  }
  return { ...rt, age_seconds: rt.age_seconds + Math.floor(elapsed / 1000) };
}

// What a failed status refresh shows as current evidence: nothing is known now.
export function unavailableRuntime() {
  return invalidRuntime('unavailable');
}

// One line describing a snapshot that is no longer current (kept only as history).
export function describeHistoricalRuntime(rt, savedRev, receivedAtMs, nowMs) {
  const ago = Number.isFinite(nowMs) && Number.isFinite(receivedAtMs) && nowMs >= receivedAtMs
    ? `${Math.floor((nowMs - receivedAtMs) / 1000)}s ago` : 'earlier';
  if (!rt || rt.evidence !== 'fresh') {
    return `Last successful status (received ${ago}, revision ${savedRev}) already had ${rt ? rt.evidence : 'no'} evidence.`;
  }
  const info = describeRuntimeEvidence(rt, savedRev);
  return `Last successful status (received ${ago}, revision ${savedRev}) was fresh then: ${info.adoptionPill.label}; ${info.deliveryPill.label}. Historical only: it may no longer be true.`;
}

export function describeRuntimeEvidence(rt, savedRev) {
  if (rt.evidence !== 'fresh') {
    const cls = ['unreadable', 'invalid', 'unavailable'].includes(rt.evidence) ? 'critical' : 'warning';
    const ageText = rt.evidence === 'stale' && rt.age_seconds !== null ? ` (${rt.age_seconds}s old; max ${MAX_EVIDENCE_AGE}s)` : '';
    const expiredText = rt.expired ? ' It was fresh when loaded but has expired on this page; refresh status for current evidence.' : '';
    return {
      evidencePill: { label: `Evidence: ${rt.evidence}`, cls },
      evidenceDetail: `Runtime status is ${rt.evidence}${ageText}.${expiredText} Do not assume alerting is healthy, adopted, or inactive.`,
      adoptionPill: { label: 'Adoption: unknown', cls: 'unknown' },
      adoptionDetail: 'Runtime adoption cannot be confirmed without fresh alert-engine evidence.',
      deliveryPill: { label: 'Delivery: unknown', cls: 'unknown' },
      deliveryDetail: 'Delivery evidence cannot be confirmed without fresh alert-engine evidence.'
    };
  }
  const evDetail = `Fresh alert-engine status (${rt.age_seconds}s old when displayed; generated ${fmtEpoch(rt.generated_at)}). Master alerting is ${rt.alerting_enabled ? 'enabled' : 'disabled'}. Shown as fresh for at most ${MAX_EVIDENCE_AGE}s; then adoption and delivery become unknown.`;
  let adoptionPill = { label: `Adoption: ${rt.adoption}`, cls: 'unknown' };
  let adoptionDetail = 'No runtime adoption record for this domain yet.';
  if (rt.adoption === 'held') {
    adoptionPill = { label: `Held: ${rt.hold}`, cls: rt.hold === 'preferences_unreadable' ? 'critical' : 'warning' };
    adoptionDetail = rt.hold === 'preferences_unreadable'
      ? 'Alert engine cannot read preferences; domain notes are held unconsumed.'
      : rt.hold === 'silenced' ? 'Global alerting is silenced (*); domain notes are held.'
        : 'Master alerting is disabled in alerting.conf; domain notes are held.';
  } else if (rt.adoption === 'current') {
    adoptionPill = { label: `Adopted rev ${rt.adopted_revision}`, cls: 'acknowledged' };
    adoptionDetail = `Alert engine adopted saved revision ${rt.adopted_revision}. Adoption does not prove delivery.`;
  } else if (rt.adoption === 'pending') {
    adoptionPill = { label: `Pending (adopted rev ${rt.adopted_revision})`, cls: 'warning' };
    adoptionDetail = `Saved revision ${savedRev} has not been adopted by the alert engine yet (currently on rev ${rt.adopted_revision}).`;
  } else if (rt.adoption === 'mismatch') {
    adoptionPill = { label: `Mismatch (adopted rev ${rt.adopted_revision})`, cls: 'warning' };
    adoptionDetail = `Engine adoption (rev ${rt.adopted_revision}) does not match saved revision ${savedRev}. Reload to verify.`;
  }
  let deliveryPill = { label: `Delivery: ${rt.delivery}`, cls: 'unknown' };
  let deliveryDetail = 'Delivery evidence requires fresh status and current adoption.';
  if (rt.delivery === 'no_recent_failure') {
    deliveryPill = { label: 'No recent failure', cls: 'open' };
    deliveryDetail = 'No recent delivery error recorded. No recent failure and queued = 0 do not prove a message was delivered.';
  } else if (rt.delivery === 'failing') {
    deliveryPill = { label: 'Failing', cls: 'warning' };
    const bits = [];
    if (rt.failing_since !== null) bits.push(`failing since ${fmtEpoch(rt.failing_since)}`);
    if (rt.dropped_at !== null) bits.push(`notification dropped after 24h at ${fmtEpoch(rt.dropped_at)}`);
    deliveryDetail = `Recent delivery failure (${bits.join('; ') || 'see alert logs'}).`;
  } else if (rt.delivery === 'config_error') {
    deliveryPill = { label: `Config error: ${rt.reason || 'refused'}`, cls: 'critical' };
    deliveryDetail = `Telegram rejected delivery (${rt.reason || 'refused'})${rt.failing_since !== null ? ` since ${fmtEpoch(rt.failing_since)}` : ''}.`;
  } else if (rt.delivery === 'disabled') {
    deliveryPill = { label: 'Channel disabled', cls: 'closed' };
    deliveryDetail = 'Telegram channel is disabled in Master alerting.conf.';
  } else if (rt.delivery === 'not_applicable') {
    deliveryPill = { label: 'Not applicable (mode none)', cls: 'closed' };
    deliveryDetail = 'Per-domain delivery is suppressed while mode is none.';
  }
  return { evidencePill: { label: 'Evidence: fresh', cls: 'acknowledged' }, evidenceDetail: evDetail, adoptionPill, adoptionDetail, deliveryPill, deliveryDetail };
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
  try { body = await response.json(); } catch (err) { if (err && err.name === 'AbortError') throw err; }
  return read(response.status, body);
}

export function createDomainNotificationsClient({ fixture = false, baseUrl = '' } = {}) {
  if (fixture) {
    const msg = 'Notification preferences are not available in the fixture preview.';
    return {
      isFixtureMode: true,
      async get() { return { kind: 'error', status: 0, code: 'fixture', message: msg }; },
      async save() { return { kind: 'refused', status: 0, code: 'fixture', message: msg, errors: {}, currentRevision: null }; }
    };
  }
  return {
    isFixtureMode: false,
    get(domain, signal) {
      if (typeof domain !== 'string' || !DOMAIN_RE.test(domain)) {
        return Promise.resolve({ kind: 'error', status: 400, code: 'invalid_request', message: 'Invalid domain name.' });
      }
      return exchange(`${baseUrl}${NOTIFY_PREFIX}${domain}${NOTIFY_SUFFIX}`, {
        method: 'GET', headers: { Accept: 'application/json' }, signal
      }, readGet);
    },
    // Deliberately not abortable: leaving the page must not turn a write into an unknown.
    save(domain, body) {
      if (typeof domain !== 'string' || !DOMAIN_RE.test(domain)) {
        return Promise.resolve({ kind: 'refused', status: 400, code: 'invalid_request', message: 'Invalid domain name.', errors: {}, currentRevision: null });
      }
      if (new TextEncoder().encode(body).length > MAX_BODY_BYTES) return Promise.resolve({ kind: 'too_large' });
      return exchange(`${baseUrl}${NOTIFY_PREFIX}${domain}${NOTIFY_SUFFIX}`, {
        method: 'POST',
        headers: { Accept: 'application/json', 'Content-Type': 'application/json', ...csrfHeaders() },
        body
      }, readPost);
    }
  };
}
