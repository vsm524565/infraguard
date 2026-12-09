// Master alerting status view (Notifications).
// The status projection is read-only and consumes the existing Operator API v1 endpoint:
//   GET /api/v1/operator/alerting/status
// No alerting.conf access here. The Telegram settings card (telegram-settings.js) is the only
// writer: write-only credentials, enable/disable and an explicit test, through its own routes.
// Mirrors master/alert_status_view.py fail-closed evidence rules: non-fresh
// evidence never displays operational claims as healthy.

import { createTelegramSettings } from './telegram-settings.js';

export const ALERTING_STATUS_PATH = '/api/v1/operator/alerting/status';
const MAX_AGE_SECONDS = 120;
const MAX_AHEAD_SECONDS = 5;
const MAX_DISPLAY_ROWS = 25;
const EVIDENCE_STATES = new Set(['fresh', 'stale', 'missing', 'unreadable', 'invalid', 'future']);
const DELIVERIES = new Set(['no_recent_failure', 'failing', 'config_error', 'disabled']);
const REASONS = new Set(['unreachable', 'rate_limited', 'server_error', 'chat_migrated', 'bad_request', 'unauthorized', 'forbidden', 'not_found', 'refused']);
const HOLDS = new Set(['alerting_disabled', 'silenced', 'preferences_unreadable']);
const PREF_STATES = new Set(['absent', 'ok', 'unreadable']);
const DESTINATIONS = new Set(['chat', 'global', 'none', 'unconfigured']);
const CHANNELS = new Set(['telegram']);
const MASKED_RE = /^\*\*\*(?:[0-9]{4})?$/;
const DOMAIN_RE = /^[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?\.com$/;

const EVIDENCE_META = {
  fresh: { label: 'Fresh', cls: 'fresh', detail: 'Alerting status evidence is within the 120 s freshness window.' },
  stale: { label: 'Stale', cls: 'stale', detail: 'Alerting status is stale (older than 120 s). Status is unknown — not healthy; operational claims are withheld.' },
  missing: { label: 'Unknown (missing)', cls: 'unknown', detail: 'Alerting status file (alerts/channel-status.json) has not been written yet. Status is unknown — not healthy.' },
  unreadable: { label: 'Unknown (unreadable)', cls: 'critical', detail: 'Alerting status file could not be read. Status is unknown — not healthy.' },
  invalid: { label: 'Unknown (invalid)', cls: 'critical', detail: 'Alerting status payload did not match the projection contract. Status is unknown — not healthy.' },
  future: { label: 'Unknown (clock ahead)', cls: 'warning', detail: 'Alerting status timestamp is ahead of the clock by more than 5 s. Status is unknown and operational claims are withheld — not healthy.' }
};

const DELIVERY_LABELS = {
  no_recent_failure: { label: 'No recent failure', cls: 'ok' },
  failing: { label: 'Failing', cls: 'critical' },
  config_error: { label: 'Config error', cls: 'critical' },
  disabled: { label: 'Disabled', cls: 'closed' }
};

const HOLD_LABELS = {
  alerting_disabled: 'Alerting disabled (no channels configured)',
  silenced: 'Domain/global notifications held by alerts/silences.json',
  preferences_unreadable: 'Domain notification preferences unreadable (fail-closed hold)'
};

const DEST_LABELS = { chat: 'Custom chat', global: 'Global channel', none: 'Muted (none)', unconfigured: 'Unconfigured' };

function isFiniteNumber(v) {
  return typeof v === 'number' && Number.isFinite(v);
}

const isCount = v => Number.isInteger(v) && v >= 0;
const safeMasked = (v, req = false) => (v === null || v === undefined ? (req ? undefined : null) : (typeof v === 'string' && MASKED_RE.test(v) ? v : undefined));
const safeReason = v => (v === null || v === undefined ? null : (typeof v === 'string' && REASONS.has(v) ? v : undefined));

function epochToIso(epoch) {
  if (!isFiniteNumber(epoch)) return null;
  try {
    return new Date(epoch * 1000).toISOString().replace(/\.\d{3}Z$/, 'Z');
  } catch {
    return null;
  }
}

function emptyProjection(evidence, generatedAt = null, ageSeconds = null) {
  return {
    evidence,
    generated_at: generatedAt,
    age_seconds: ageSeconds,
    max_age_seconds: MAX_AGE_SECONDS,
    run_interval_seconds: null,
    alerting_enabled: null,
    channels: null,
    global: null,
    routes: null,
    preferences: null,
    domains: null
  };
}

function projectDelivery(row) {
  if (!row || typeof row !== 'object' || !DELIVERIES.has(row.delivery)) return null;
  const reason = safeReason(row.reason);
  if (reason === undefined) return null;
  return {
    delivery: row.delivery, reason,
    failing_since: isFiniteNumber(row.failing_since) ? row.failing_since : null,
    dropped_at: isFiniteNumber(row.dropped_at) ? row.dropped_at : null,
    queued: isCount(row.queued) ? row.queued : 0
  };
}

function projectRoutes(raw) {
  if (!Array.isArray(raw)) return null;
  const out = [];
  for (const r of raw) {
    const masked = r && typeof r === 'object' ? safeMasked(r.masked, true) : undefined;
    const d = projectDelivery(r);
    if (masked === undefined || !d) return null;
    out.push({ masked, ...d });
  }
  return out;
}

function projectDomains(raw) {
  if (raw === undefined || raw === null) return [];
  if (typeof raw !== 'object' || Array.isArray(raw)) return null;
  const out = [];
  for (const domain of Object.keys(raw).sort()) {
    const row = raw[domain];
    if (!DOMAIN_RE.test(domain) || !row || typeof row !== 'object' || !DESTINATIONS.has(row.destination)) return null;
    const current = row.current === null || row.current === undefined ? null : projectDelivery(row.current);
    if (row.current !== null && row.current !== undefined && !current) return null;
    out.push({ domain, destination: row.destination, current, earlier_queued: isCount(row.earlier_queued) ? row.earlier_queued : 0 });
  }
  return out;
}

export function validateAlertingProjection(body, nowSeconds) {
  if (!body || typeof body !== 'object' || body.api_version !== '1' || !body.alerting || typeof body.alerting !== 'object') {
    return emptyProjection('invalid');
  }
  const a = body.alerting;
  if (typeof a.evidence !== 'string' || !EVIDENCE_STATES.has(a.evidence)) {
    return emptyProjection('invalid');
  }
  if (a.max_age_seconds !== MAX_AGE_SECONDS) {
    return emptyProjection('invalid');
  }
  if (a.evidence !== 'fresh') {
    const gen = isFiniteNumber(a.generated_at) ? a.generated_at : null;
    const age = Number.isInteger(a.age_seconds) && a.age_seconds >= 0 ? a.age_seconds : null;
    return emptyProjection(a.evidence, gen, age);
  }
  if (!isFiniteNumber(a.generated_at)) return emptyProjection('invalid');

  // Client-side freshness recheck: fresh can only degrade to stale/future.
  if (isFiniteNumber(nowSeconds)) {
    const diff = nowSeconds - a.generated_at;
    if (diff > MAX_AGE_SECONDS) {
      return emptyProjection('stale', a.generated_at, Math.floor(diff));
    }
    if (diff < -MAX_AHEAD_SECONDS) {
      return emptyProjection('future', a.generated_at, null);
    }
  }

  if (typeof a.alerting_enabled !== 'boolean' || !Array.isArray(a.channels)
      || !Number.isInteger(a.run_interval_seconds) || !a.global || typeof a.global !== 'object'
      || !DELIVERIES.has(a.global.delivery) || !a.preferences || typeof a.preferences !== 'object'
      || !PREF_STATES.has(a.preferences.state)) {
    return emptyProjection('invalid');
  }
  if (a.preferences.hold !== null && !HOLDS.has(a.preferences.hold)) {
    return emptyProjection('invalid');
  }
  const globalMasked = safeMasked(a.global.masked);
  const globalReason = safeReason(a.global.reason);
  const routes = projectRoutes(a.routes);
  const domains = projectDomains(a.domains);
  if (!a.channels.every(c => typeof c === 'string' && CHANNELS.has(c))
      || globalMasked === undefined || globalReason === undefined || routes === null || domains === null) {
    return emptyProjection('invalid');
  }

  const serverAge = isCount(a.age_seconds) ? a.age_seconds : 0;
  const age = Math.max(serverAge, isFiniteNumber(nowSeconds) ? Math.max(0, Math.floor(nowSeconds - a.generated_at)) : serverAge);
  if (age > MAX_AGE_SECONDS) return emptyProjection('stale', a.generated_at, age);

  return {
    evidence: 'fresh',
    generated_at: a.generated_at,
    age_seconds: age,
    max_age_seconds: MAX_AGE_SECONDS,
    run_interval_seconds: a.run_interval_seconds,
    alerting_enabled: a.alerting_enabled,
    channels: [...a.channels],
    global: {
      destination_configured: Boolean(a.global.destination_configured),
      masked: globalMasked,
      delivery: a.global.delivery,
      reason: globalReason,
      failing_since: isFiniteNumber(a.global.failing_since) ? a.global.failing_since : null,
      dropped_at: isFiniteNumber(a.global.dropped_at) ? a.global.dropped_at : null,
      queued: isCount(a.global.queued) ? a.global.queued : 0
    },
    routes,
    preferences: {
      state: a.preferences.state,
      hold: a.preferences.hold,
      held_notes: isCount(a.preferences.held_notes) ? a.preferences.held_notes : 0,
      suppressed: isCount(a.preferences.suppressed) ? a.preferences.suppressed : 0,
      legacy: isCount(a.preferences.legacy) ? a.preferences.legacy : 0,
      unattributed_queued: isCount(a.preferences.unattributed_queued) ? a.preferences.unattributed_queued : null
    },
    domains
  };
}

function fixtureAlertingStatus(scenario, nowSeconds) {
  if (scenario === 'unavailable') {
    return { status: 503, body: { api_version: '1', error: { code: 'upstream_unavailable', message: 'The operator API cannot be reached.' } } };
  }
  if (scenario === 'empty') {
    return { status: 200, body: { api_version: '1', alerting: emptyProjection('missing') } };
  }
  if (scenario === 'stale') {
    return { status: 200, body: { api_version: '1', alerting: emptyProjection('stale', nowSeconds - 300, 300) } };
  }
  return {
    status: 200,
    body: {
      api_version: '1',
      alerting: {
        evidence: 'fresh',
        generated_at: nowSeconds - 15,
        age_seconds: 15,
        max_age_seconds: MAX_AGE_SECONDS,
        run_interval_seconds: 30,
        alerting_enabled: true,
        channels: ['telegram'],
        global: {
          destination_configured: true,
          masked: '***7890',
          delivery: 'no_recent_failure',
          reason: null,
          failing_since: null,
          dropped_at: null,
          queued: 0
        },
        routes: [{ masked: '***4321', delivery: 'config_error', reason: 'chat_migrated', failing_since: nowSeconds - 900, dropped_at: null, queued: 2 }],
        preferences: {
          state: 'ok',
          hold: null,
          held_notes: 0,
          adopted: { 'billing.com': 2, 'example.com': 1 },
          suppressed: 0,
          legacy: 0,
          unattributed_queued: 1
        },
        domains: {
          'billing.com': { destination: 'chat', current: { delivery: 'config_error', reason: 'chat_migrated', failing_since: nowSeconds - 900, dropped_at: null, queued: 2 }, earlier_queued: 1 },
          'example.com': { destination: 'global', current: null, earlier_queued: 0 }
        }
      }
    }
  };
}

export function createMasterStatusController({
  isFixtureMode = false,
  getScenario = () => 'normal',
  baseUrl = '',
  fetchImpl = null,
  nowMs = () => Date.now(),
  el, pill, fmtTime, announce, screen, renderShellError
}) {
  let expiryTimer = null;
  // One card for the lifetime of the controller: a repaint of the status (for example when its
  // evidence expires) must not wipe what is being typed.
  const telegram = createTelegramSettings({ el, pill, fmtTime, announce, fixture: isFixtureMode });
  function destroy() {
    telegram.destroy();
    if (expiryTimer !== null) {
      window.clearTimeout(expiryTimer);
      expiryTimer = null;
    }
  }

  async function fetchStatus(signal) {
    if (isFixtureMode) {
      const nowSeconds = nowMs() / 1000;
      return { res: fixtureAlertingStatus(getScenario(), nowSeconds), nowSeconds };
    }
    const doFetch = fetchImpl || window.fetch.bind(window);
    let response;
    try {
      response = await doFetch(`${baseUrl}${ALERTING_STATUS_PATH}`, {
        method: 'GET',
        mode: 'same-origin',
        credentials: 'same-origin',
        cache: 'no-store',
        redirect: 'error',
        headers: { Accept: 'application/json' },
        signal
      });
    } catch (err) {
      if (err && err.name === 'AbortError') throw err;
      return {
        res: { status: 503, body: { api_version: '1', error: { code: 'upstream_unavailable', message: 'The Master alerting status endpoint could not be reached.' } } },
        nowSeconds: nowMs() / 1000
      };
    }
    let body = null;
    try {
      body = await response.json();
    } catch (err) {
      if (err && err.name === 'AbortError') throw err;
      return {
        res: { status: 502, body: { api_version: '1', error: { code: 'upstream_invalid', message: `Alerting status returned non-JSON (HTTP ${response.status}).` } } },
        nowSeconds: nowMs() / 1000
      };
    }
    return { res: { status: response.status, body }, nowSeconds: nowMs() / 1000 };
  }

  function renderDeliveryPill(delivery) {
    const info = DELIVERY_LABELS[delivery] || { label: delivery || 'Unknown', cls: 'unknown' };
    return pill(info.label, info.cls);
  }

  function renderRoutesAndDomains(p) {
    const rows = [...p.routes.map(r => [true, r]), ...p.domains.map(d => [false, d])];
    if (!rows.length) {
      return el('section', { class: 'card', id: 'notifications-delivery' },
        el('h2', {}, 'Masked routes & domain delivery'),
        el('p', { class: 'muted' }, p.preferences.hold
          ? 'Per-domain delivery rows are withheld while a delivery hold is active.'
          : 'No custom Telegram routes or per-domain delivery rows are currently reported.')
      );
    }
    const tbody = el('tbody', { role: 'rowgroup' });
    for (const [isRoute, r] of rows.slice(0, MAX_DISPLAY_ROWS)) {
      const cur = isRoute ? r : r.current;
      const timing = cur && (cur.failing_since || cur.dropped_at)
        ? [cur.failing_since && `Failing ${fmtTime(epochToIso(cur.failing_since))}`, cur.dropped_at && `Dropped ${fmtTime(epochToIso(cur.dropped_at))}`].filter(Boolean).join(' · ')
        : '—';
      tbody.append(el('tr', { role: 'row' },
        el('td', { role: 'cell', 'data-label': 'Scope' }, isRoute ? 'Custom route' : `Domain · ${DEST_LABELS[r.destination] || r.destination}`),
        el('td', { role: 'cell', 'data-label': 'Target', class: isRoute ? 'mono' : '' },
          isRoute ? r.masked : el('a', { class: 'link mono', href: `#/domains/${encodeURIComponent(r.domain)}/notifications` }, r.domain)),
        el('td', { role: 'cell', 'data-label': 'Delivery' },
          cur ? el('div', { class: 'pill-row' }, renderDeliveryPill(cur.delivery), cur.reason ? el('span', { class: 'mono' }, cur.reason) : null)
            : (r.destination === 'global' ? renderDeliveryPill(p.global.delivery) : pill(DEST_LABELS[r.destination] || r.destination, 'closed'))),
        el('td', { role: 'cell', 'data-label': 'Queued', class: 'tabular' },
          isRoute ? String(r.queued) : `${cur ? cur.queued : '—'}${r.earlier_queued > 0 ? ` (+${r.earlier_queued} earlier)` : ''}`),
        el('td', { role: 'cell', 'data-label': 'Timing', class: 'tabular' }, timing)
      ));
    }
    const headers = ['Scope', 'Target', 'Delivery', 'Queued', 'Timing'].map(h => el('th', { scope: 'col', role: 'columnheader' }, h));
    return el('section', { class: 'card', id: 'notifications-delivery' },
      el('h2', {}, 'Masked routes & domain delivery'),
      rows.length > MAX_DISPLAY_ROWS ? el('p', { class: 'muted tabular' }, `Showing first ${MAX_DISPLAY_ROWS} of ${rows.length} routes and domains.`) : null,
      el('div', { class: 'table-wrap' }, el('table', { class: 'responsive-table', role: 'table' },
        el('thead', { role: 'rowgroup' }, el('tr', { role: 'row' }, ...headers)), tbody))
    );
  }

  async function render(signal) {
    destroy();
    if (signal) {
      if (signal.aborted) return { focusTarget: null };
      signal.addEventListener('abort', destroy, { once: true });
    }
    screen.setAttribute('aria-busy', 'true');
    screen.replaceChildren(
      el('h1', { id: 'page-title' }, 'Notifications'),
      el('div', { class: 'banner info', role: 'status' },
        el('div', {}, el('strong', {}, 'Loading… '), 'Fetching alerting status from GET /api/v1/operator/alerting/status…')
      )
    );

    const { res, nowSeconds } = await fetchStatus(signal);
    if (signal && signal.aborted) return { focusTarget: null };
    if (res.status !== 200) {
      const err = res.body && res.body.error
        ? res.body.error
        : { code: 'state_unavailable', message: 'Master alerting status could not be read.' };
      if (renderShellError) {
        renderShellError('Notifications', res.status, err, '#/servers', 'Open Servers');
      }
      return { focusTarget: null };
    }

    let p = validateAlertingProjection(res.body, nowSeconds);
    let exactAge = p.age_seconds;
    let remainingMs = 0;
    if (p.evidence === 'fresh') {
      const serverAge = isCount(res.body?.alerting?.age_seconds) ? res.body.alerting.age_seconds : 0;
      exactAge = Math.max(serverAge, Math.max(0, nowSeconds - p.generated_at));
      remainingMs = Math.ceil((MAX_AGE_SECONDS - exactAge) * 1000);
      if (remainingMs <= 0) {
        p = emptyProjection('stale', p.generated_at, Math.floor(exactAge));
      } else {
        p = { ...p, age_seconds: Math.floor(exactAge) };
      }
    }
    telegram.mount(signal);
    const meta = paint(p);
    if (p.evidence === 'fresh' && remainingMs > 0) {
      const startedMs = performance.now();
      expiryTimer = window.setTimeout(() => {
        expiryTimer = null;
        if (signal && signal.aborted) return;
        const elapsedSec = (performance.now() - startedMs) / 1000;
        paint(emptyProjection('stale', p.generated_at, Math.max(MAX_AGE_SECONDS, Math.floor(exactAge + elapsedSec))));
        announce('Notifications status expired and is now stale; operational claims withheld.');
      }, remainingMs);
    }
    announce(`Notifications status loaded: evidence ${meta.label.toLowerCase()}.`);
    return { focusTarget: 'heading' };
  }

  function paint(p) {
    const meta = EVIDENCE_META[p.evidence] || EVIDENCE_META.invalid;
    const generatedIso = epochToIso(p.generated_at);
    screen.removeAttribute('aria-busy');

    const heading = el('div', { class: 'heading' },
      el('div', {},
        el('h1', { id: 'page-title' }, 'Notifications'),
        el('p', { class: 'muted mono' }, `${ALERTING_STATUS_PATH} · Read-only alerting readiness`)
      ),
      el('div', { class: 'actions' }, pill(`Evidence: ${meta.label}`, meta.cls))
    );

    const evidenceBanner = el('div', {
      class: `banner ${p.evidence === 'fresh' ? 'info' : (p.evidence === 'unreadable' || p.evidence === 'invalid' ? 'err' : 'warn')}`,
      role: p.evidence === 'fresh' ? 'status' : 'alert',
      id: 'master-evidence-banner'
    },
      el('div', {},
        el('strong', {}, `Evidence ${meta.label.toLowerCase()}. `),
        meta.detail,
        generatedIso ? el('span', { class: 'subline tabular' },
          `Generated ${fmtTime(generatedIso)}${p.age_seconds !== null ? ` (${p.age_seconds}s ago, window ${p.max_age_seconds}s)` : ''}`
        ) : null
      )
    );

    const cards = [telegram.element];
    if (p.evidence === 'fresh') {
      const g = p.global;
      const prefs = p.preferences;

      if (prefs.hold) {
        cards.push(
          el('div', { class: 'banner warn', role: 'status', id: 'master-hold-banner' },
            el('div', {},
              el('strong', {}, 'Delivery hold active: '),
              HOLD_LABELS[prefs.hold] || prefs.hold,
              prefs.held_notes > 0 ? ` (${prefs.held_notes} pending note${prefs.held_notes === 1 ? '' : 's'} held)` : ''
            )
          )
        );
      }

      cards.push(
        el('section', { class: 'card', id: 'master-global-channel' },
          el('div', { class: 'heading' },
            el('h2', {}, 'Global alerting channel'),
            pill(p.alerting_enabled ? 'Enabled' : 'Disabled', p.alerting_enabled ? 'ok' : 'closed')
          ),
          el('dl', { class: 'kv tabular' },
            el('div', {}, el('dt', {}, 'Channels'), el('dd', { class: 'mono' }, p.channels.length ? p.channels.join(', ') : 'None')),
            el('div', {}, el('dt', {}, 'Destination'), el('dd', { class: 'mono' }, g.destination_configured ? (g.masked || 'Configured') : 'Not configured')),
            el('div', {}, el('dt', {}, 'Delivery status'), el('dd', {}, renderDeliveryPill(g.delivery))),
            el('div', {}, el('dt', {}, 'Failure code'), el('dd', { class: 'mono' }, g.reason || 'None')),
            el('div', {}, el('dt', {}, 'Queued'), el('dd', {}, String(g.queued))),
            el('div', {}, el('dt', {}, 'Failing since'), el('dd', {}, fmtTime(epochToIso(g.failing_since)))),
            el('div', {}, el('dt', {}, 'Last dropped'), el('dd', {}, fmtTime(epochToIso(g.dropped_at))))
          )
        ),
        renderRoutesAndDomains(p),
        el('section', { class: 'card', id: 'master-runtime-summary' },
          el('h2', {}, 'Alert engine runtime summary'),
          el('dl', { class: 'kv tabular' },
            el('div', {}, el('dt', {}, 'Preferences store'), el('dd', {}, pill(prefs.state, prefs.state === 'ok' ? 'ok' : (prefs.state === 'unreadable' ? 'critical' : 'unknown')))),
            el('div', {}, el('dt', {}, 'Active hold'), el('dd', {}, prefs.hold ? pill(prefs.hold, 'warning') : el('span', { class: 'muted' }, 'None'))),
            el('div', {}, el('dt', {}, 'Run interval'), el('dd', {}, `${p.run_interval_seconds}s`)),
            el('div', {}, el('dt', {}, 'Unattributed queued'), el('dd', {}, prefs.unattributed_queued === null ? el('span', { class: 'muted' }, 'Withheld') : String(prefs.unattributed_queued))),
            el('div', {}, el('dt', {}, 'Suppressed / Legacy notes'), el('dd', {}, `${prefs.suppressed} suppressed · ${prefs.legacy} legacy`))
          )
        )
      );
    }

    const isolationCard = el('section', { class: 'card placeholder-card', id: 'master-isolation-note' },
      el('h2', {}, 'Scope & token isolation'),
      el('p', { class: 'muted' }, 'The delivery status reads only the allowlisted operator API projection. The bot token is write-only: the panel sends it once to the Master, which stores it where only the alerting service can read it. The token and raw chat IDs are never shown here and never readable by the panel. Domain notification routing is unchanged.')
    );

    screen.replaceChildren(heading, evidenceBanner, el('div', { class: 'stack' }, ...cards, isolationCard));
    return meta;
  }

  return { render, destroy };
}
