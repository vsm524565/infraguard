// Add domain draft model and the setup preview client.
// The preview is POST /api/v1/operator/domains/setup/preview through the same-origin
// panel gateway (master/panel_gateway.py). It checks a draft and saves nothing:
// no configuration, crontab or Telegram message is written or sent by this client.

export const PREVIEW_PATH = '/api/v1/operator/domains/setup/preview';
export const MAX_DRAFT_BYTES = 16384;          // domain_setup.MAX_DRAFT_BYTES
export const STEPS = ['domain', 'schedules', 'notifications', 'review'];
export const STEP_LABELS = { domain: 'Domain', schedules: 'Check schedules', notifications: 'Notifications', review: 'Review' };

// Order and defaults of master/domain_setup.py (CHECKS, DEFAULT_SCHEDULES).
export const CHECKS = [
  { name: 'dns', label: 'DNS resolution', schedule: '* * * * *' },
  { name: 'https', label: 'Primary HTTPS and content', schedule: '* * * * *', required: true },
  { name: 'tls', label: 'TLS certificate expiry', schedule: '0 * * * *' },
  { name: 'http', label: 'HTTP redirects', schedule: '15 * * * *' },
  { name: 'mail_dns', label: 'Mail and delegation DNS', schedule: '30 * * * *' },
  { name: 'registration', label: 'Registration expiry (RDAP)', schedule: '0 9 * * *' }
];

export const PRESETS = [
  ['Every minute', '* * * * *'], ['Every 5 minutes', '*/5 * * * *'], ['Every 15 minutes', '*/15 * * * *'],
  ['Hourly', '0 * * * *'], ['Daily at 09:00', '0 9 * * *']
];

// Bounds for text shown from an answer: the page never renders unbounded lists or strings.
const MAX_MESSAGES = 20;
const MAX_TEXT = 300;
const MAX_RUNS = 3;

export function newDraft() {
  const checks = {};
  for (const c of CHECKS) checks[c.name] = { enabled: true, schedule: c.schedule };
  return {
    domain: '', include_www: true, timezone: 'UTC', checks,
    notifications: { channel: 'none', connection: 'default', destination: '', notify_on_recovery: true }
  };
}

// The request body for a draft. The wizard keeps every typed value (so edits survive
// switching a check off or the channel to "none"), but only sends what applies.
export function draftBody(draft) {
  const checks = {};
  for (const c of CHECKS) {
    const entry = draft.checks[c.name];
    checks[c.name] = entry.enabled || c.required
      ? { enabled: true, schedule: entry.schedule }
      : { enabled: false };
  }
  const n = draft.notifications;
  const notifications = n.channel === 'telegram'
    ? { channel: 'telegram', connection: n.connection, destination: n.destination, notify_on_recovery: n.notify_on_recovery }
    : { channel: 'none' };
  return { domain: draft.domain, include_www: draft.include_www, timezone: draft.timezone, checks, notifications };
}

export function draftJson(draft) {
  return JSON.stringify(draftBody(draft));
}

export function safeText(value) {
  const text = typeof value === 'string' ? value : String(value ?? '');
  // Control characters are dropped; the page renders text nodes only, never HTML.
  const clean = text.replace(/[\u0000-\u001f\u007f]/g, ' ');
  return clean.length > MAX_TEXT ? `${clean.slice(0, MAX_TEXT)}…` : clean;
}

// A 200 preview answer reduced to what the page renders, or null when its shape
// is not the documented one (the gateway checks the same before passing it on).
export function readResult(body) {
  if (!body || typeof body !== 'object' || body.api_version !== '1' || typeof body.valid !== 'boolean') return null;
  const errors = {};
  for (const step of STEPS) {
    const list = body.errors && body.errors[step];
    if (!Array.isArray(list)) return null;
    errors[step] = list.slice(0, MAX_MESSAGES).map(safeText);
  }
  const runs = {};
  const raw = body.next_runs && typeof body.next_runs === 'object' ? body.next_runs : {};
  for (const c of CHECKS) {
    if (!Array.isArray(raw[c.name])) continue;
    runs[c.name] = raw[c.name].slice(0, MAX_RUNS)
      .filter(r => r && typeof r.slot === 'string')
      .map(r => ({ slot: safeText(r.slot), local: typeof r.local === 'string' ? safeText(r.local) : '' }));
  }
  const target = body.target && Array.isArray(body.target.hostnames)
    ? { url: safeText(body.target.url), hostnames: body.target.hostnames.slice(0, 4).map(safeText) }
    : null;
  const config = body.config && Array.isArray(body.config.domains) ? body.config : null;
  const checks = {};
  if (config && config.domains[0] && config.domains[0].checks) {
    for (const c of CHECKS) {
      const entry = config.domains[0].checks[c.name];
      if (entry) checks[c.name] = { enabled: entry.enabled === true, schedule: safeText(entry.schedule) };
    }
  }
  const n = body.notifications;
  const notifications = n && typeof n === 'object'
    ? { channel: safeText(n.channel), destination: n.destination ? safeText(n.destination) : '',
        connection: n.connection ? safeText(n.connection) : '', notify_on_recovery: n.notify_on_recovery !== false }
    : null;
  return {
    valid: body.valid, errors, runs, target, notifications,
    config: config ? { timezone: safeText(config.timezone), checks } : null
  };
}

// Outcome kinds: 'result' (a preview ran), 'error' (gateway or API refused, with
// status/code/message), 'network' (no answer reached the page), 'invalid' (answer
// not understood), 'too_large' (not sent).
function classify(status, body) {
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

// The authenticated web layer (master/panel/app.py) puts the session's CSRF token
// in <meta name="infraguard-csrf">; the preview POST must echo it. The
// unauthenticated local harness has no such tag and does not check it.
// Also used by the Save client (domain-save-client.js).
export function csrfHeaders() {
  const meta = typeof document === 'undefined' ? null : document.querySelector('meta[name="infraguard-csrf"]');
  const token = meta ? meta.getAttribute('content') : '';
  return token ? { 'X-CSRF-Token': token } : {};
}

function liveClient(baseUrl) {
  return {
    async preview(json, signal) {
      let response;
      try {
        response = await fetch(`${baseUrl}${PREVIEW_PATH}`, {
          method: 'POST',
          mode: 'same-origin',
          credentials: 'same-origin',
          cache: 'no-store',
          redirect: 'error',
          headers: { Accept: 'application/json', 'Content-Type': 'application/json', ...csrfHeaders() },
          body: json,
          signal
        });
      } catch (err) {
        if (err && err.name === 'AbortError') throw err;
        return { kind: 'network' };
      }
      let body;
      try {
        body = await response.json();
      } catch (err) {
        if (err && err.name === 'AbortError') throw err;
        return { kind: 'invalid', status: response.status };
      }
      return classify(response.status, body);
    }
  };
}

// Synthetic answers for the explicit ?fixture preview mode only. They follow the
// documented result shape; the real rules live in master/domain_setup.py.
function fixtureClient(getScenario, nowIso) {
  const DOMAIN_RE = /^[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?\.com$/;
  const FIELD_RE = /^[0-9*,/-]+(?:\s+[0-9*,/-]+){4}$/;
  return {
    async preview(json, signal) {
      await new Promise(resolve => setTimeout(resolve, 250));
      if (signal && signal.aborted) throw new DOMException('Aborted', 'AbortError');
      const scenario = getScenario();
      if (scenario === 'unavailable') return { kind: 'network' };
      if (scenario === 'domains_503') {
        return classify(503, { api_version: '1', error: { code: 'upstream_unavailable', message: 'The operator API cannot be reached.' } });
      }
      const draft = JSON.parse(json);
      const errors = { domain: [], schedules: [], notifications: [], review: [] };
      const domain = draft.domain.trim().toLowerCase().replace(/\.$/, '');
      if (!domain) errors.domain.push('domain: enter the domain name');
      else if (/[/:]/.test(domain)) errors.domain.push('domain: enter a host name such as example.com, not a URL');
      else if (!DOMAIN_RE.test(domain)) errors.domain.push('domain: must be a registered .com name such as example.com');
      const runs = {};
      const base = Date.parse(nowIso);
      CHECKS.forEach((c, index) => {
        const entry = draft.checks[c.name];
        if (!entry.enabled) { runs[c.name] = []; return; }
        if (!FIELD_RE.test(entry.schedule.trim())) {
          errors.schedules.push(`checks.${c.name}.schedule: '${entry.schedule}' is not a valid schedule`);
          return;
        }
        runs[c.name] = [1, 2, 3].map(k => {
          const slot = new Date(base + (k * (index + 1)) * 60000).toISOString().replace(/\.\d{3}Z$/, 'Z');
          return { slot, local: `${slot.slice(0, 10)} ${slot.slice(11, 16)} UTC` };
        });
      });
      const n = draft.notifications;
      if (n.channel === 'telegram' && !/^-?[0-9]{1,20}$/.test((n.destination || '').trim())) {
        errors.notifications.push('notifications.destination: must be a Telegram chat ID such as -1001234567890');
      }
      const valid = !Object.values(errors).some(list => list.length);
      const okConfig = !errors.domain.length && !errors.schedules.length;
      const checks = {};
      for (const c of CHECKS) checks[c.name] = { enabled: draft.checks[c.name].enabled, schedule: draft.checks[c.name].schedule || c.schedule };
      return classify(200, {
        api_version: '1', valid, errors,
        config: okConfig ? { timezone: draft.timezone, domains: [{ domain, checks }] } : null,
        target: domain && !errors.domain.length
          ? { url: `https://${domain}/`, hostnames: draft.include_www ? [domain, `www.${domain}`] : [domain] } : null,
        notifications: errors.notifications.length ? null : (n.channel === 'telegram' ? { ...n, destination: n.destination.trim() } : { channel: 'none' }),
        next_runs: okConfig ? runs : {}
      });
    }
  };
}

export function createSetupPreviewClient({ fixture = false, getScenario = () => 'normal', nowIso = new Date().toISOString(), baseUrl = '' } = {}) {
  const client = fixture ? fixtureClient(getScenario, nowIso) : liveClient(baseUrl);
  return {
    isFixtureMode: fixture,
    async preview(draft, signal) {
      const json = draftJson(draft);
      if (new TextEncoder().encode(json).length > MAX_DRAFT_BYTES) return { kind: 'too_large' };
      return client.preview(json, signal);
    }
  };
}
