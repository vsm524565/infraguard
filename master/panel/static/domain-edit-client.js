// Saved-domain schedule edit client (backend v2 contract).
// Entry GET and Update POST are served by the authenticated panel process
// (master/panel/app.py, domain_writes.py); Preview stays on the operator socket.
// In ?fixture preview mode and the read-only harness, editing is unavailable.

import {
  CHECKS, MAX_DRAFT_BYTES, PREVIEW_PATH, STEPS,
  csrfHeaders, readResult, safeText
} from './domain-setup-client.js';
import { newRequestId } from './domain-save-client.js';

export const ENTRY_PREFIX = '/api/v1/panel/domains/setup/entry/';
export const UPDATE_PATH = '/api/v1/panel/domains/setup/update';
export const MAX_SAVE_BYTES = MAX_DRAFT_BYTES + 1024;
const MAX_REVISION = 999999999;
const MAX_COUNT = 500;
export const DOMAIN_RE = /^[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?\.com$/;
export const FINAL_STATUSES = [400, 401, 403, 404, 409, 413, 415, 422];
export const BACKEND_STATUSES = [404, 409, 422];
export const CHECK_DOMAINS = 'An earlier try of this update was not confirmed and may have saved; check Domains before starting a new edit.';

export { newRequestId };

const isRevision = v => Number.isInteger(v) && v >= 0 && v <= MAX_REVISION;
const isCount = v => Number.isInteger(v) && v >= 0 && v <= MAX_COUNT;

export function normalizeSchedule(value) {
  return String(value ?? '').trim().replace(/\s+/g, ' ');
}

export function cloneEditDraft(draft) {
  const checks = {};
  for (const c of CHECKS) {
    const entry = draft.checks[c.name];
    checks[c.name] = { enabled: c.required ? true : entry.enabled === true, schedule: String(entry.schedule ?? '') };
  }
  return {
    domain: String(draft.domain ?? ''),
    include_www: draft.include_www === true,
    timezone: String(draft.timezone ?? ''),
    checks,
    notifications: { channel: 'none' }
  };
}

// Complete edit draft with explicit include_www, timezone, all six {enabled, schedule}
// pairs (retaining typed schedules when off, never substituting defaults) and
// notifications: {channel: "none"}. Used identically for Preview and Update.
export function editDraftBody(draft) {
  const checks = {};
  for (const c of CHECKS) {
    const entry = draft.checks[c.name];
    checks[c.name] = {
      enabled: c.required ? true : entry.enabled === true,
      schedule: String(entry.schedule ?? '')
    };
  }
  return {
    domain: String(draft.domain ?? ''),
    include_www: draft.include_www === true,
    timezone: String(draft.timezone ?? ''),
    checks,
    notifications: { channel: 'none' }
  };
}

export function editDraftJson(draft) {
  return JSON.stringify(editDraftBody(draft));
}

// Exact serialized update payload for one attempt; built once and resent byte-for-byte on retries.
export function updateBody(requestId, expectedRevision, domain, draftJsonStr) {
  return `{"request_id":${JSON.stringify(requestId)},"expected_revision":${expectedRevision},"domain":${JSON.stringify(domain)},"draft":${draftJsonStr}}`;
}

// Semantic diff matching master/domain_setup_update.py (whitespace-collapsed schedules).
export function diffDraft(original, current) {
  const tzBefore = String(original.timezone ?? '').trim();
  const tzAfter = String(current.timezone ?? '').trim();
  const includeWww = {
    changed: (original.include_www === true) !== (current.include_www === true),
    before: original.include_www === true,
    after: current.include_www === true
  };
  const timezone = { changed: tzBefore !== tzAfter, before: tzBefore, after: tzAfter };
  const checks = CHECKS.map(c => {
    const b = original.checks[c.name];
    const a = current.checks[c.name];
    const bOn = c.required ? true : b.enabled === true;
    const aOn = c.required ? true : a.enabled === true;
    const bSched = normalizeSchedule(b.schedule);
    const aSched = normalizeSchedule(a.schedule);
    let state = 'unchanged';
    if (!bOn && aOn) state = 'enabling';
    else if (bOn && !aOn) state = 'disabling';
    else if (bSched !== aSched) state = 'changed';
    return {
      name: c.name, label: c.label, required: Boolean(c.required), state,
      before: { enabled: bOn, schedule: bSched },
      after: { enabled: aOn, schedule: aSched }
    };
  });
  const hasChanges = includeWww.changed || timezone.changed || checks.some(c => c.state !== 'unchanged');
  return { includeWww, timezone, checks, hasChanges };
}

function readEntry(status, body) {
  if (status === 200 && body && body.api_version === '1'
      && isRevision(body.revision) && typeof body.timezone === 'string' && isCount(body.other_domains)
      && body.draft && typeof body.draft === 'object' && body.preserved && typeof body.preserved === 'object') {
    const d = body.draft;
    const p = body.preserved;
    const validPreserved = typeof p.marker === 'boolean'
      && typeof p.require_http_redirect === 'boolean'
      && typeof p.require_www_redirect === 'boolean'
      && isCount(p.dkim_selectors);
    const validTop = typeof d.domain === 'string' && DOMAIN_RE.test(d.domain)
      && typeof d.include_www === 'boolean' && typeof d.timezone === 'string'
      && d.checks && typeof d.checks === 'object'
      && d.notifications && d.notifications.channel === 'none';
    if (validTop && validPreserved) {
      const checks = {};
      let okChecks = true;
      for (const c of CHECKS) {
        const entry = d.checks[c.name];
        if (!entry || typeof entry !== 'object' || typeof entry.enabled !== 'boolean' || typeof entry.schedule !== 'string') {
          okChecks = false;
          break;
        }
        checks[c.name] = { enabled: c.required ? true : entry.enabled, schedule: safeText(entry.schedule) };
      }
      if (okChecks) {
        return {
          kind: 'entry',
          revision: body.revision,
          timezone: safeText(body.timezone),
          otherDomains: body.other_domains,
          draft: {
            domain: d.domain,
            include_www: d.include_www,
            timezone: safeText(d.timezone),
            checks,
            notifications: { channel: 'none' }
          },
          // Bounded summary only; marker text is never returned or stored.
          preserved: {
            marker: p.marker,
            require_http_redirect: p.require_http_redirect,
            require_www_redirect: p.require_www_redirect,
            dkim_selectors: p.dkim_selectors
          }
        };
      }
    }
  }
  const err = body && body.error;
  if (err && typeof err.code === 'string' && typeof err.message === 'string') {
    return { kind: 'error', status, code: safeText(err.code), message: safeText(err.message) };
  }
  return { kind: 'invalid', status };
}

function readPreview(status, body) {
  if (status === 200) {
    const result = readResult(body);
    return result ? { kind: 'result', result } : { kind: 'invalid', status };
  }
  const err = body && body.error;
  if (err && typeof err.code === 'string' && typeof err.message === 'string') {
    return { kind: 'error', status, code: safeText(err.code), message: safeText(err.message) };
  }
  return { kind: 'invalid', status };
}

function readUpdate(status, body) {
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

export function describeLoadError(domain, e) {
  let title = 'Editing schedules is unavailable';
  let detail = e.message || 'The saved domain entry could not be loaded.';
  let cls = 'warn';
  let canRetry = false;
  if (e.kind === 'network') {
    cls = 'err'; canRetry = true; title = 'Could not reach the Master panel';
    detail = 'Check your connection and retry loading the saved schedules.';
  } else if (e.kind === 'invalid') {
    cls = 'err'; canRetry = true; title = `Unreadable entry response (HTTP ${e.status})`;
    detail = 'The panel received an unexpected answer while loading saved schedules.';
  } else if (e.code === 'fixture') {
    title = 'Unavailable in fixture preview';
  } else if (e.status === 404 && e.code !== 'domain_missing') {
    title = 'Unavailable in read-only harness';
    detail = 'Editing saved schedules is not available from this page (read-only harness).';
  } else if (e.status === 403 && e.code === 'saving_disabled') {
    title = 'Saving is disabled on this Master';
    detail = 'An administrator must enable domain saving in the panel configuration before schedules can be edited.';
  } else if (e.status === 404 && e.code === 'domain_missing') {
    title = `${domain} is not configured`;
    detail = `${domain} was not found in the saved domain configuration.`;
  } else if (e.status === 401) {
    cls = 'err'; title = 'Your panel session has ended'; detail = 'Sign in again to view or edit saved schedules.';
  } else if (e.status === 503) {
    cls = 'err'; canRetry = true; title = 'Saved configuration is unreadable';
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
    title = 'The panel did not receive an answer to the save.';
    detail = `It may or may not have been saved. ${retry}`;
  } else if (r.kind === 'too_large') {
    title = 'The update payload exceeds the panel size limit and was not sent.'; detail = nothing;
  } else if (r.kind === 'invalid') {
    title = `The panel received a save answer it does not understand (HTTP ${r.status}).`;
    detail = `It may or may not have been saved. ${retry}`;
  } else if (r.status === 202) {
    cls = 'warn'; title = 'The Master may have saved these schedules but has not confirmed completion yet.';
    detail = `${r.message} ${retry}`;
  } else if (r.code === 'busy') {
    cls = 'warn'; title = 'Another configuration save is in progress.'; detail = `Try again in a moment. ${retry}`;
  } else if (r.code === 'stale_revision') {
    cls = 'warn'; showReload = true;
    title = 'The saved configuration changed since these schedules were loaded.';
    detail = `Prepared at revision ${a.baseRevision}${r.currentRevision !== null ? `; current revision is ${r.currentRevision}` : ''}. Reload current schedules and review again before saving. ${nothing}`;
  } else if (r.code === 'domain_missing') {
    cls = 'warn'; showDomains = true; title = r.message;
    detail = `This domain is no longer in the saved configuration. ${nothing}`;
  } else if (r.code === 'request_reused') {
    title = r.message; detail = `Run preview again to start a new save request. ${nothing}`;
  } else if (r.status === 401) {
    showDomains = a.unresolved; title = 'Your panel session has ended.';
    detail = a.unresolved
      ? 'An earlier try of this update was not confirmed and may have saved. Sign in again (a hard reload drops this draft and retry key), then check Domains before starting a new edit.'
      : 'Sign in again. Reloading the panel loses this draft, so note your changes first. Nothing was saved.';
  } else if (r.status === 403) {
    showDomains = a.unresolved; title = r.message;
    detail = r.code === 'saving_disabled' ? nothing
      : a.unresolved ? `Reloading the panel drops this draft and its retry key. ${nothing}`
        : 'Reload the panel and try again. Nothing was saved.';
  } else if (FINAL_STATUSES.includes(r.status)) {
    showDomains = a.unresolved; title = r.message; detail = `The request was refused. ${nothing}`;
  } else if (r.status === 503) {
    title = r.message; detail = `Retry when the Master is available. ${retry}`;
  } else {
    title = r.message; detail = `It may or may not have been saved. ${retry}`;
  }
  return { r, title, detail, cls, showReload, showDomains };
}

export function describePreviewStatus(valid, unresolved = false) {
  if (valid) {
    return {
      title: 'The Master accepted this edit draft. ',
      detail: unresolved
        ? `This preview does not save changes. ${CHECK_DOMAINS} Use Retry save below to resend the exact original request.`
        : 'This preview does not save changes.'
    };
  }
  return {
    title: 'The Master found problems in this edit draft. ',
    detail: unresolved
      ? `This preview does not save changes. ${CHECK_DOMAINS} Your exact original retry request is still preserved below.`
      : 'This preview does not save changes. Fix them and preview again.'
  };
}

export function describePreviewFailure(o, unresolved = false) {
  const extra = unresolved ? ` ${CHECK_DOMAINS} Your exact original retry request is preserved below.` : '';
  if (o.kind === 'network') return { title: 'The preview could not reach the Master panel. ', detail: `This preview does not save changes. Check your connection and try again. Your edits are kept.${extra}` };
  if (o.kind === 'too_large') return { title: 'The draft is larger than 16 KiB and was not sent. ', detail: `This preview does not save changes. Shorten values and try again.${extra}` };
  if (o.kind === 'invalid') return { title: `The panel received an unreadable preview answer (HTTP ${o.status}). `, detail: `This preview does not save changes. Your edits are kept; try again.${extra}` };
  return { status: o.status, code: o.code, title: o.message, detail: `This preview does not save changes. Your edits are kept.${extra}` };
}

export function describeSaveUnavailable(st, unresolved = false) {
  const extra = unresolved ? ` ${CHECK_DOMAINS} Your exact original retry request is preserved below.` : '';
  if (!st || st.kind === 'network') return `Saving status is unavailable: the panel could not read the saved configuration state. Run preview again.${extra}`;
  if (st.kind === 'state') return `Saving is not enabled on this Master. An administrator enables it in the panel configuration.${extra}`;
  if (st.code === 'fixture') return st.message;
  if (st.status === 404) return `Saving is not available from this page (read-only harness).${extra}`;
  return `Saving status is unavailable (HTTP ${st.status} · ${st.code}): ${st.message}${extra}`;
}

export function describeSaveIntro(domain, loadedRev, a, liveRev) {
  if (a && a.unresolved) {
    const moved = liveRev !== null && a.baseRevision !== liveRev
      ? ` The configuration is now revision ${liveRev}, possibly because that update went through.` : '';
    return `Retry save resends the update of ${domain} prepared at revision ${a.baseRevision} with the same request.${moved} If it was saved, the Master answers duplicate and never saves twice. `;
  }
  return `Save updates ${domain} in place from revision ${loadedRev} to revision ${loadedRev + 1}. `;
}

export function describeUnresolvedNotice(baseRevision, diverged) {
  if (diverged) {
    return {
      title: 'Unconfirmed save retry binding preserved. ',
      detail: `You changed this draft while an earlier update (prepared at revision ${baseRevision}) is still unconfirmed and may have saved. Restore that draft to retry the exact original request, or abandon the retry binding after checking Domains.`
    };
  }
  return {
    title: 'An earlier update for this domain is still unconfirmed. ',
    detail: `Keep this draft to retry the exact request prepared at revision ${baseRevision}; editing pauses new saves until you restore or abandon the retry binding.`
  };
}

export function createDomainEditClient({ fixture = false, baseUrl = '' } = {}) {
  if (fixture) {
    const msg = 'Editing saved schedules is not available in the fixture preview.';
    return {
      isFixtureMode: true,
      async entry() { return { kind: 'error', status: 0, code: 'fixture', message: msg }; },
      async preview() { return { kind: 'error', status: 0, code: 'fixture', message: msg }; },
      async update() { return { kind: 'refused', status: 0, code: 'fixture', message: msg, errors: {}, currentRevision: null }; }
    };
  }
  return {
    isFixtureMode: false,
    entry(domain, signal) {
      if (typeof domain !== 'string' || !DOMAIN_RE.test(domain)) {
        return Promise.resolve({ kind: 'error', status: 400, code: 'invalid_request', message: 'Invalid domain name.' });
      }
      return exchange(`${baseUrl}${ENTRY_PREFIX}${domain}`, {
        method: 'GET', headers: { Accept: 'application/json' }, signal
      }, readEntry);
    },
    preview(draft, signal) {
      const json = editDraftJson(draft);
      if (new TextEncoder().encode(json).length > MAX_DRAFT_BYTES) return Promise.resolve({ kind: 'too_large' });
      return exchange(`${baseUrl}${PREVIEW_PATH}`, {
        method: 'POST',
        headers: { Accept: 'application/json', 'Content-Type': 'application/json', ...csrfHeaders() },
        body: json,
        signal
      }, readPreview);
    },
    // Deliberately not abortable: leaving the page must not turn an edit save into an unknown.
    update(body) {
      if (new TextEncoder().encode(body).length > MAX_SAVE_BYTES) return Promise.resolve({ kind: 'too_large' });
      return exchange(`${baseUrl}${UPDATE_PATH}`, {
        method: 'POST',
        headers: { Accept: 'application/json', 'Content-Type': 'application/json', ...csrfHeaders() },
        body
      }, readUpdate);
    }
  };
}
