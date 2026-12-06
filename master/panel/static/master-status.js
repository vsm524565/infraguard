// Read-only Master alerting status view.
// Consumes the existing Operator API v1 endpoint:
//   GET /api/v1/operator/alerting/status
// Strictly read-only: no writes, no token handling, no alerting.conf access.
// Mirrors master/alert_status_view.py fail-closed evidence rules: non-fresh
// evidence never displays operational claims as healthy.

export const ALERTING_STATUS_PATH = '/api/v1/operator/alerting/status';
const MAX_AGE_SECONDS = 120;
const MAX_AHEAD_SECONDS = 5;
const EVIDENCE_STATES = new Set(['fresh', 'stale', 'missing', 'unreadable', 'invalid', 'future']);
const DELIVERIES = new Set(['no_recent_failure', 'failing', 'config_error', 'disabled']);
const HOLDS = new Set(['alerting_disabled', 'silenced', 'preferences_unreadable']);
const PREF_STATES = new Set(['absent', 'ok', 'unreadable']);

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

function isFiniteNumber(v) {
  return typeof v === 'number' && Number.isFinite(v);
}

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
    preferences: null
  };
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

  const age = isFiniteNumber(nowSeconds)
    ? Math.max(0, Math.floor(nowSeconds - a.generated_at))
    : (Number.isInteger(a.age_seconds) && a.age_seconds >= 0 ? a.age_seconds : 0);

  return {
    evidence: 'fresh',
    generated_at: a.generated_at,
    age_seconds: age,
    max_age_seconds: MAX_AGE_SECONDS,
    run_interval_seconds: a.run_interval_seconds,
    alerting_enabled: a.alerting_enabled,
    channels: a.channels.filter(c => typeof c === 'string'),
    global: {
      destination_configured: Boolean(a.global.destination_configured),
      masked: typeof a.global.masked === 'string' ? a.global.masked : null,
      delivery: a.global.delivery,
      reason: typeof a.global.reason === 'string' ? a.global.reason : null,
      failing_since: isFiniteNumber(a.global.failing_since) ? a.global.failing_since : null,
      dropped_at: isFiniteNumber(a.global.dropped_at) ? a.global.dropped_at : null,
      queued: Number.isInteger(a.global.queued) && a.global.queued >= 0 ? a.global.queued : 0
    },
    routes: Array.isArray(a.routes) ? a.routes.filter(r => r && typeof r === 'object' && DELIVERIES.has(r.delivery)) : [],
    preferences: {
      state: a.preferences.state,
      hold: a.preferences.hold,
      held_notes: Number.isInteger(a.preferences.held_notes) ? a.preferences.held_notes : 0,
      suppressed: Number.isInteger(a.preferences.suppressed) ? a.preferences.suppressed : 0,
      legacy: Number.isInteger(a.preferences.legacy) ? a.preferences.legacy : 0,
      unattributed_queued: Number.isInteger(a.preferences.unattributed_queued) ? a.preferences.unattributed_queued : null
    }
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
        routes: [],
        preferences: {
          state: 'ok',
          hold: null,
          held_notes: 0,
          adopted: {},
          suppressed: 0,
          legacy: 0,
          unattributed_queued: 0
        },
        domains: {}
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
  async function fetchStatus(signal) {
    const nowSeconds = nowMs() / 1000;
    if (isFixtureMode) {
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
        nowSeconds
      };
    }
    let body = null;
    try {
      body = await response.json();
    } catch (err) {
      if (err && err.name === 'AbortError') throw err;
      return {
        res: { status: 502, body: { api_version: '1', error: { code: 'upstream_invalid', message: `Alerting status returned non-JSON (HTTP ${response.status}).` } } },
        nowSeconds
      };
    }
    return { res: { status: response.status, body }, nowSeconds };
  }

  function renderDeliveryPill(delivery) {
    const info = DELIVERY_LABELS[delivery] || { label: delivery || 'Unknown', cls: 'unknown' };
    return pill(info.label, info.cls);
  }

  async function render(signal) {
    screen.setAttribute('aria-busy', 'true');
    screen.replaceChildren(
      el('h1', { id: 'page-title' }, 'Master status'),
      el('div', { class: 'banner info', role: 'status' },
        el('div', {}, el('strong', {}, 'Loading… '), 'Fetching alerting status from GET /api/v1/operator/alerting/status…')
      )
    );

    const { res, nowSeconds } = await fetchStatus(signal);
    if (res.status !== 200) {
      const err = res.body && res.body.error
        ? res.body.error
        : { code: 'state_unavailable', message: 'Master alerting status could not be read.' };
      if (renderShellError) {
        renderShellError('Master status', res.status, err, '#/servers', 'Open Servers');
      }
      return { focusTarget: null };
    }

    const p = validateAlertingProjection(res.body, nowSeconds);
    const meta = EVIDENCE_META[p.evidence] || EVIDENCE_META.invalid;
    const generatedIso = epochToIso(p.generated_at);
    screen.removeAttribute('aria-busy');

    const heading = el('div', { class: 'heading' },
      el('div', {},
        el('h1', { id: 'page-title' }, 'Master status'),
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

    const cards = [];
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
        el('div', { class: 'stats', 'aria-label': 'Alerting overview' },
          el('div', { class: 'card stat-card' },
            el('span', { class: 'muted' }, 'Alerting'),
            el('strong', {}, p.alerting_enabled ? 'Enabled' : 'Disabled')
          ),
          el('div', { class: 'card stat-card' },
            el('span', { class: 'muted' }, 'Global delivery'),
            el('div', { class: 'pill-row', style: 'margin-top:6px' }, renderDeliveryPill(g.delivery)),
            g.reason ? el('span', { class: 'subline mono' }, `Reason: ${g.reason}`) : null
          ),
          el('div', { class: 'card stat-card' },
            el('span', { class: 'muted' }, 'Queued global'),
            el('strong', { class: 'tabular' }, String(g.queued))
          ),
          el('div', { class: 'card stat-card' },
            el('span', { class: 'muted' }, 'Run interval'),
            el('strong', { class: 'tabular' }, `${p.run_interval_seconds}s`)
          )
        ),
        el('section', { class: 'card', id: 'master-global-channel' },
          el('h2', {}, 'Global alerting channel'),
          el('dl', { class: 'kv tabular' },
            el('div', {}, el('dt', {}, 'Channels'), el('dd', { class: 'mono' }, p.channels.length ? p.channels.join(', ') : 'None')),
            el('div', {}, el('dt', {}, 'Destination'), el('dd', { class: 'mono' }, g.destination_configured ? (g.masked || 'Configured') : 'Not configured')),
            el('div', {}, el('dt', {}, 'Delivery status'), el('dd', {}, renderDeliveryPill(g.delivery))),
            el('div', {}, el('dt', {}, 'Failure code'), el('dd', { class: 'mono' }, g.reason || 'None')),
            el('div', {}, el('dt', {}, 'Failing since'), el('dd', {}, fmtTime(epochToIso(g.failing_since)))),
            el('div', {}, el('dt', {}, 'Last dropped'), el('dd', {}, fmtTime(epochToIso(g.dropped_at))))
          )
        ),
        el('section', { class: 'card', id: 'master-runtime-summary' },
          el('h2', {}, 'Alert engine runtime summary'),
          el('dl', { class: 'kv tabular' },
            el('div', {}, el('dt', {}, 'Preferences store'), el('dd', {}, pill(prefs.state, prefs.state === 'ok' ? 'ok' : (prefs.state === 'unreadable' ? 'critical' : 'unknown')))),
            el('div', {}, el('dt', {}, 'Active hold'), el('dd', {}, prefs.hold ? pill(prefs.hold, 'warning') : el('span', { class: 'muted' }, 'None'))),
            el('div', {}, el('dt', {}, 'Custom routes observed'), el('dd', {}, String(p.routes.length))),
            el('div', {}, el('dt', {}, 'Suppressed / Legacy notes'), el('dd', {}, `${prefs.suppressed} suppressed · ${prefs.legacy} legacy`))
          )
        )
      );
    }

    const isolationCard = el('section', { class: 'card placeholder-card', id: 'master-isolation-note' },
      el('h2', {}, 'Read-only scope & token isolation'),
      el('p', { class: 'muted' }, 'This view reads only the allowlisted operator API projection. Bot tokens and raw chat IDs are never readable by the panel process or shown here; Master alerting setup and credentials remain CLI-managed.')
    );

    screen.replaceChildren(heading, evidenceBanner, el('div', { class: 'stack' }, ...cards, isolationCard));
    announce(`Master alerting status loaded: evidence ${meta.label.toLowerCase()}.`);
    return { focusTarget: 'heading' };
  }

  return { render };
}
