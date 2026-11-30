// Operator API v1 read-only client adapter.
// Default mode uses same-origin GET fetch() against the Master panel gateway.
// Fixture mode is enabled ONLY explicitly via ?fixture=1 (or ?fixture=<scenario>).

export const API_VERSION = '1';
export const REFERENCE_NOW_UTC = '2026-11-29T09:30:00Z';

const DOMAIN_RE = /^[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?\.com$/;
const UUID_RE = /^[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}$/;
const INCIDENT_ID_RE = /^[0-9a-f]{32}$/;
const ASCII_DIGITS_RE = /^[0-9]{1,6}$/;

function apiErr(status, code, message) {
  return { status, body: { api_version: API_VERSION, error: { code, message } } };
}

export function parseStrictQuery(rawQuery, allowedKeys) {
  if (!rawQuery) return { ok: true, params: {} };
  const params = {};
  for (const pair of rawQuery.split('&')) {
    const eq = pair.indexOf('=');
    if (eq === -1) return { ok: false, response: apiErr(400, 'invalid_request', 'Query string is not valid.') };
    let key;
    let val;
    try {
      key = decodeURIComponent(pair.slice(0, eq).replace(/\+/g, ' '));
      val = decodeURIComponent(pair.slice(eq + 1).replace(/\+/g, ' '));
    } catch {
      return { ok: false, response: apiErr(400, 'invalid_request', 'Query string is not valid.') };
    }
    if (!allowedKeys.has(key)) {
      return { ok: false, response: apiErr(400, 'invalid_request', `Unknown parameter: ${key}.`) };
    }
    if (Object.prototype.hasOwnProperty.call(params, key)) {
      return { ok: false, response: apiErr(400, 'invalid_request', 'Each parameter may be given once.') };
    }
    params[key] = val;
  }
  return { ok: true, params };
}

export function getPreviewConfig(search = window.location.search) {
  const sp = new URLSearchParams(search);
  if (!sp.has('fixture')) return { enabled: false, scenario: 'normal' };
  const val = (sp.get('fixture') || '').trim().toLowerCase();
  if (val === '0' || val === 'false' || val === 'off') return { enabled: false, scenario: 'normal' };
  const allowed = new Set(['normal', 'empty', 'stale', 'domains_503', 'incidents_503', 'unavailable']);
  return { enabled: true, scenario: allowed.has(val) ? val : 'normal' };
}

function encodeB64(value) {
  return btoa(JSON.stringify(value)).replace(/\+/g, '-').replace(/\//g, '_').replace(/=+$/, '');
}

function decodeB64(token, expectArray) {
  if (typeof token !== 'string' || !token.length || !/^[\x20-\x7e]+$/.test(token)) return null;
  try {
    const padded = token.replace(/-/g, '+').replace(/_/g, '/') + '==='.slice((token.length + 3) % 4);
    const parsed = JSON.parse(atob(padded));
    if (expectArray) {
      return Array.isArray(parsed) && parsed.length === 1 && typeof parsed[0] === 'string' ? parsed[0] : null;
    }
    return parsed && Number.isInteger(parsed.o) && parsed.o >= 0 ? parsed.o : null;
  } catch {
    return null;
  }
}

function parseLimitParam(params, defaultVal) {
  if (!Object.prototype.hasOwnProperty.call(params, 'limit')) return { ok: true, value: defaultVal };
  const raw = params.limit;
  if (!ASCII_DIGITS_RE.test(raw)) {
    return { ok: false, response: apiErr(400, 'invalid_request', 'limit must be a whole number from 1 to 500.') };
  }
  const n = Number(raw);
  if (n < 1 || n > 500) {
    return { ok: false, response: apiErr(400, 'invalid_request', 'limit must be a whole number from 1 to 500.') };
  }
  return { ok: true, value: n };
}

// ---------------------------------------------------------------------------
// Fixture datasets (behind the client adapter; active only when ?fixture=1)
// ---------------------------------------------------------------------------
function buildFixtures() {
  const agents = [
    {
      agent_id: '11111111-1111-4111-8111-111111111101', hostname: 'db-02', agent_version: '0.3.13',
      liveness: 'online', last_seen: '2026-11-29T09:29:42Z', enrolled_at: '2026-11-10T08:00:00Z',
      highest_severity: 'CRITICAL',
      problems: [{ component: 'disk', severity: 'CRITICAL' }, { component: 'services', severity: 'WARNING' }],
      components: [
        { component: 'cpu', status: 'OK', observed_at: '2026-11-29T09:29:30Z', delivery: 'live', metrics: { usage_pct: '34' } },
        { component: 'disk', status: 'CRITICAL', observed_at: '2026-11-29T09:29:30Z', delivery: 'live', metrics: { mount: '/', used_pct: '94' } },
        { component: 'services', status: 'WARNING', observed_at: '2026-11-29T09:29:30Z', delivery: 'live', metrics: { degraded: 'pgbouncer' } }
      ],
      recent_changes: [
        { component: 'services', previous_status: 'OK', new_status: 'WARNING', observed_at: '2026-11-29T09:10:00Z', recorded_at: '2026-11-29T09:10:02Z', delivery: 'live' },
        { component: 'disk', previous_status: 'WARNING', new_status: 'CRITICAL', observed_at: '2026-11-29T08:40:00Z', recorded_at: '2026-11-29T08:40:03Z', delivery: 'live' }
      ]
    },
    {
      agent_id: '11111111-1111-4111-8111-111111111102', hostname: 'edge-01', agent_version: '0.3.13',
      liveness: 'online', last_seen: '2026-11-29T09:29:51Z', enrolled_at: '2026-11-08T12:15:00Z',
      highest_severity: 'OK', problems: [],
      components: [{ component: 'cpu', status: 'OK', observed_at: '2026-11-29T09:29:40Z', delivery: 'live', metrics: { usage_pct: '19' } }],
      recent_changes: []
    },
    {
      agent_id: '11111111-1111-4111-8111-111111111103', hostname: 'edge-02', agent_version: null,
      liveness: 'never_seen', last_seen: null, enrolled_at: '2026-11-29T09:12:00Z',
      highest_severity: 'OK', problems: [], components: [], recent_changes: []
    },
    {
      agent_id: '11111111-1111-4111-8111-111111111104', hostname: 'worker-03', agent_version: '0.3.12',
      liveness: 'stale', last_seen: '2026-11-29T09:22:10Z', enrolled_at: '2026-11-05T14:00:00Z',
      highest_severity: 'WARNING', problems: [{ component: 'memory', severity: 'WARNING' }],
      components: [{ component: 'memory', status: 'WARNING', observed_at: '2026-11-29T09:18:00Z', delivery: 'delayed', metrics: { used_pct: '88' } }],
      recent_changes: []
    },
    {
      agent_id: '11111111-1111-4111-8111-111111111105', hostname: 'worker-04', agent_version: '0.3.13',
      liveness: 'offline', last_seen: '2026-11-29T08:55:00Z', enrolled_at: '2026-11-05T14:05:00Z',
      highest_severity: 'CRITICAL', problems: [{ component: 'liveness', severity: 'CRITICAL' }],
      components: [], recent_changes: []
    }
  ];

  // Generic Agent & Master incidents only (strictly excludes domain incidents)
  const incidents = [
    {
      incident_id: 'a1b2c3d4e5f60718293a4b5c6d7e8f01', revision: '9f8e7d6c5b4a3210',
      agent_id: '11111111-1111-4111-8111-111111111101', hostname: 'db-02',
      component: 'services', item: 'pgbouncer', severity: 'WARNING', peak_severity: 'WARNING',
      summary: 'service pgbouncer activating', condition: 'active',
      condition_since: '2026-11-29T09:10:00Z', recovered_at: null, lifecycle: 'open',
      acknowledged_at: null, acknowledged_by: null, closed_at: null, closed_by: null, close_reason: null,
      silenced_until: null, notified: true, reported_late: false, flapping: false, source: 'current',
      timeline: [{ at: '2026-11-29T09:10:00Z', event: 'condition_started' }]
    },
    {
      incident_id: 'a1b2c3d4e5f60718293a4b5c6d7e8f03', revision: '5c4d3e2f10987654',
      agent_id: '11111111-1111-4111-8111-111111111105', hostname: 'worker-04',
      component: 'liveness', item: null, severity: 'CRITICAL', peak_severity: 'CRITICAL',
      summary: 'Agent offline', condition: 'active',
      condition_since: '2026-11-29T08:58:00Z', recovered_at: null, lifecycle: 'acknowledged',
      acknowledged_at: '2026-11-29T09:04:12Z', acknowledged_by: { uid: 1001, user: 'ops-oncall' },
      closed_at: null, closed_by: null, close_reason: null, silenced_until: '2026-11-29T11:00:00Z',
      notified: true, reported_late: false, flapping: false, source: 'current',
      timeline: [{ at: '2026-11-29T08:58:00Z', event: 'condition_started' }]
    },
    {
      incident_id: 'a1b2c3d4e5f60718293a4b5c6d7e8f04', revision: '3e2f109876543210',
      agent_id: '11111111-1111-4111-8111-111111111101', hostname: 'db-02',
      component: 'disk', item: '/', severity: 'CRITICAL', peak_severity: 'CRITICAL',
      summary: 'disk / at 94%', condition: 'active',
      condition_since: '2026-11-29T08:40:00Z', recovered_at: null, lifecycle: 'closed',
      acknowledged_at: '2026-11-29T08:45:00Z', acknowledged_by: { uid: 1001, user: 'ops-oncall' },
      closed_at: '2026-11-29T08:52:00Z', closed_by: { uid: 1001, user: 'ops-oncall' },
      close_reason: 'WAL cleanup running; keeping closed while disk drains',
      silenced_until: null, notified: true, reported_late: false, flapping: false, source: 'current',
      timeline: [
        { at: '2026-11-29T08:25:00Z', event: 'first_started' },
        { at: '2026-11-29T08:40:00Z', event: 'severity_changed' }
      ]
    },
    {
      incident_id: 'a1b2c3d4e5f60718293a4b5c6d7e8f05', revision: '1f2e3d4c5b6a7980',
      agent_id: '11111111-1111-4111-8111-111111111102', hostname: 'edge-01',
      component: 'services', item: 'nginx', severity: 'WARNING', peak_severity: 'WARNING',
      summary: 'service nginx inactive', condition: 'recovered',
      condition_since: '2026-11-29T07:12:00Z', recovered_at: '2026-11-29T07:22:00Z', lifecycle: 'open',
      acknowledged_at: null, acknowledged_by: null, closed_at: null, closed_by: null, close_reason: null,
      silenced_until: null, notified: true, reported_late: false, flapping: false, source: 'current',
      timeline: [
        { at: '2026-11-29T07:12:00Z', event: 'condition_started' },
        { at: '2026-11-29T07:22:00Z', event: 'recovered' }
      ]
    }
  ];

  // 8 domains from checkpoint 839cbed (including real-backend-derived partial-probe.com)
  const domains = [
    {
      domain: 'alpha-staging.com', primary_endpoint: 'alpha-staging.com',
      endpoints: ['alpha-staging.com', 'www.alpha-staging.com'],
      primary: null, freshness: 'awaiting', endpoint_issues: [], last_observation: null,
      open_incidents: [], checks: [],
      expiry: { certificate: null, registration: null },
      incidents: { open: [], recent: [] }
    },
    {
      domain: 'checkout-edge.com', primary_endpoint: 'checkout-edge.com',
      endpoints: ['checkout-edge.com', 'www.checkout-edge.com'],
      primary: { status: 'DOWN', reason: 'Expected HTTP 200, got HTTP 503', slot: '2026-11-29T09:29:00Z', last_success_slot: '2026-11-29T09:25:00Z', consecutive_failed: 4 },
      freshness: 'fresh',
      endpoint_issues: [
        { check: 'https', endpoint: 'www.checkout-edge.com', target: '203.0.113.44', outcome: 'FAIL', reason: 'Expected HTTP 200, got HTTP 503' },
        { check: 'tls', endpoint: 'checkout-edge.com', target: '203.0.113.44', outcome: 'WARNING', reason: 'Certificate expires in 5 days' }
      ],
      last_observation: { slot: '2026-11-29T09:29:00Z', received_at: '2026-11-29T09:29:14Z', probe_label: 'local' },
      open_incidents: [
        { incident_id: 'checkout-edge.com:availability:1795944360', check: 'availability', severity: 'CRITICAL', since_slot: '2026-11-29T09:26:00Z', summary: 'Primary HTTPS DOWN for 3 consecutive slots (HTTP 503)' },
        { incident_id: 'checkout-edge.com:certificate:1795507200', check: 'certificate', severity: 'CRITICAL', since_slot: '2026-11-24T08:00:00Z', summary: 'The TLS certificate of checkout-edge.com expires in 5 days' }
      ],
      checks: [
        { check: 'https', slot: '2026-11-29T09:29:00Z', received_at: '2026-11-29T09:29:14Z', probe_label: 'local', config_revision: 3, freshness: 'fresh', next_due: '2026-11-29T09:30:00Z',
          observations: [{ check: 'https', endpoint: 'checkout-edge.com', target: '203.0.113.44', outcome: 'FAIL', reason: 'Expected HTTP 200, got HTTP 503', observed_at: '2026-11-29T09:29:05Z', evidence: { code: 503, expected_code: 200 } }] },
        { check: 'tls', slot: '2026-11-29T09:00:00Z', received_at: '2026-11-29T09:00:18Z', probe_label: 'local', config_revision: 3, freshness: 'fresh', next_due: '2026-11-29T10:00:00Z',
          observations: [{ check: 'tls', endpoint: 'checkout-edge.com', target: '203.0.113.44', outcome: 'WARNING', reason: 'Certificate expires in 5 days', observed_at: '2026-11-29T09:00:05Z', evidence: { protocol: 'TLSv1.3', days_remaining: 5 } }] }
      ],
      expiry: {
        certificate: { outcome: 'WARNING', expires_at: '2026-12-04T09:00:00Z', days_remaining: 5, checked_at: '2026-11-29T09:00:05Z' },
        registration: { outcome: 'PASS', expires_at: '2027-06-27T09:00:00Z', days_remaining: 210, checked_at: '2026-11-29T09:00:09Z', error: null }
      },
      incidents: {
        open: [
          {
            incident_id: 'checkout-edge.com:availability:1795944360', domain: 'checkout-edge.com', check: 'availability', condition: 'active',
            probe_id: 'local-1', probe_label: 'local', severity: 'CRITICAL', peak_severity: 'CRITICAL',
            expires_at: null, days_remaining: null, since_slot: '2026-11-29T09:26:00Z', opened_at: '2026-11-29T09:28:15Z',
            recovered_slot: null, recovered_at: null, summary: 'Primary HTTPS DOWN for 3 consecutive slots (HTTP 503)',
            evidence: [{ slot: '2026-11-29T09:26:00Z', reason: 'Expected HTTP 200, got HTTP 503' }, { slot: '2026-11-29T09:27:00Z', reason: 'Expected HTTP 200, got HTTP 503' }, { slot: '2026-11-29T09:28:00Z', reason: 'Expected HTTP 200, got HTTP 503' }],
            timeline: [{ event: 'opened', slot: '2026-11-29T09:28:00Z', recorded_at: '2026-11-29T09:28:15Z', detail: '3 consecutive DOWN primary HTTPS slots starting 2026-11-29T09:26:00Z' }]
          },
          {
            incident_id: 'checkout-edge.com:certificate:1795507200', domain: 'checkout-edge.com', check: 'certificate', condition: 'active',
            probe_id: 'local-1', probe_label: 'local', severity: 'CRITICAL', peak_severity: 'CRITICAL',
            expires_at: '2026-12-04T09:00:00Z', days_remaining: 5, since_slot: '2026-11-24T08:00:00Z', opened_at: '2026-11-24T08:00:18Z',
            recovered_slot: null, recovered_at: null, summary: 'The TLS certificate of checkout-edge.com expires in 5 days',
            evidence: [{ slot: '2026-11-29T09:00:00Z', reason: 'Certificate expires in 5 days' }],
            timeline: [
              { event: 'opened', slot: '2026-11-24T08:00:00Z', recorded_at: '2026-11-24T08:00:18Z', detail: 'Apex certificate below 30-day threshold (10 days remaining, WARNING)' },
              { event: 'severity_changed', slot: '2026-11-27T09:00:00Z', recorded_at: '2026-11-27T09:00:19Z', detail: 'Escalated from WARNING to CRITICAL (6 days remaining)' }
            ]
          }
        ],
        recent: []
      }
    },
    {
      domain: 'example.com', primary_endpoint: 'example.com', endpoints: ['example.com', 'www.example.com'],
      primary: { status: 'UP', reason: 'HTTP 200 with the expected marker', slot: '2026-11-29T09:29:00Z', last_success_slot: '2026-11-29T09:29:00Z', consecutive_failed: 0 },
      freshness: 'fresh', endpoint_issues: [],
      last_observation: { slot: '2026-11-29T09:29:00Z', received_at: '2026-11-29T09:29:12Z', probe_label: 'local' },
      open_incidents: [],
      checks: [
        { check: 'https', slot: '2026-11-29T09:29:00Z', received_at: '2026-11-29T09:29:12Z', probe_label: 'local', config_revision: 1, freshness: 'fresh', next_due: '2026-11-29T09:30:00Z',
          observations: [{ check: 'https', endpoint: 'example.com', target: '93.184.216.34', outcome: 'PASS', reason: 'HTTP 200 with the expected marker', observed_at: '2026-11-29T09:29:04Z', evidence: { code: 200, marker_found: true } }] }
      ],
      expiry: {
        certificate: { outcome: 'PASS', expires_at: '2027-03-21T09:00:00Z', days_remaining: 112, checked_at: '2026-11-29T09:00:04Z' },
        registration: { outcome: 'PASS', expires_at: '2027-09-15T04:00:00Z', days_remaining: 290, checked_at: '2026-11-29T09:00:06Z', error: null }
      },
      incidents: { open: [], recent: [] }
    },
    {
      domain: 'legacy-portal.com', primary_endpoint: 'legacy-portal.com', endpoints: ['legacy-portal.com', 'www.legacy-portal.com'],
      // Note: primary.slot (09:10) intentionally differs from last_observation.slot (09:25 mail_dns) to prove stale advisory uses primary.slot
      primary: { status: 'UP', reason: 'HTTP 200 with the expected marker', slot: '2026-11-29T09:10:00Z', last_success_slot: '2026-11-29T09:10:00Z', consecutive_failed: 0 },
      freshness: 'stale',
      endpoint_issues: [
        { check: 'mail_dns', endpoint: 'legacy-portal.com', target: null, outcome: 'WARNING', reason: 'DMARC record missing' },
        { check: 'registration', endpoint: 'legacy-portal.com', target: null, outcome: 'WARNING', reason: 'Registration expires in 18 days' }
      ],
      last_observation: { slot: '2026-11-29T09:25:00Z', received_at: '2026-11-29T09:25:11Z', probe_label: 'local' },
      open_incidents: [{ incident_id: 'legacy-portal.com:registration:1795856400', check: 'registration', severity: 'WARNING', since_slot: '2026-11-28T09:00:00Z', summary: 'Domain registration of legacy-portal.com expires in 18 days' }],
      checks: [
        { check: 'https', slot: '2026-11-29T09:10:00Z', received_at: '2026-11-29T09:10:15Z', probe_label: 'local', config_revision: 2, freshness: 'stale', next_due: '2026-11-29T09:11:00Z',
          observations: [{ check: 'https', endpoint: 'legacy-portal.com', target: '198.51.100.19', outcome: 'PASS', reason: 'HTTP 200 with the expected marker', observed_at: '2026-11-29T09:10:05Z', evidence: { code: 200 } }] },
        { check: 'mail_dns', slot: '2026-11-29T09:25:00Z', received_at: '2026-11-29T09:25:11Z', probe_label: 'local', config_revision: 2, freshness: 'fresh', next_due: '2026-11-29T10:25:00Z',
          observations: [{ check: 'mail_dns', endpoint: 'legacy-portal.com', target: null, outcome: 'WARNING', reason: 'DMARC record missing', observed_at: '2026-11-29T09:25:04Z', evidence: { spf_present: true, dmarc_present: false } }] }
      ],
      expiry: {
        certificate: { outcome: 'PASS', expires_at: '2027-04-02T00:00:00Z', days_remaining: 124, checked_at: '2026-11-29T09:00:04Z' },
        registration: { outcome: 'WARNING', expires_at: '2026-12-17T09:00:00Z', days_remaining: 18, checked_at: '2026-11-29T09:00:08Z', error: null }
      },
      incidents: {
        open: [{
          incident_id: 'legacy-portal.com:registration:1795856400', domain: 'legacy-portal.com', check: 'registration', condition: 'active',
          probe_id: 'local-1', probe_label: 'local', severity: 'WARNING', peak_severity: 'WARNING',
          expires_at: '2026-12-17T09:00:00Z', days_remaining: 18, since_slot: '2026-11-28T09:00:00Z', opened_at: '2026-11-28T09:00:22Z',
          recovered_slot: null, recovered_at: null, summary: 'Domain registration of legacy-portal.com expires in 18 days',
          evidence: [{ slot: '2026-11-29T09:00:00Z', reason: 'Registration expires in 18 days' }],
          timeline: [{ event: 'opened', slot: '2026-11-28T09:00:00Z', recorded_at: '2026-11-28T09:00:22Z', detail: 'Registration below 30-day threshold (19 days remaining, WARNING)' }]
        }],
        recent: []
      }
    },
    {
      domain: 'metrics-hub.com', primary_endpoint: 'metrics-hub.com', endpoints: ['metrics-hub.com'],
      primary: { status: 'DEGRADED', reason: 'Apex HTTPS passed, apex certificate expires in 14 days', slot: '2026-11-29T09:29:00Z', last_success_slot: '2026-11-29T09:29:00Z', consecutive_failed: 0 },
      freshness: 'fresh',
      endpoint_issues: [
        { check: 'tls', endpoint: 'metrics-hub.com', target: '198.51.100.77', outcome: 'WARNING', reason: 'Certificate expires in 14 days' },
        { check: 'registration', endpoint: 'metrics-hub.com', target: null, outcome: 'UNKNOWN', reason: 'Registration lookup failed' }
      ],
      last_observation: { slot: '2026-11-29T09:29:00Z', received_at: '2026-11-29T09:29:16Z', probe_label: 'local' },
      open_incidents: [{ incident_id: 'metrics-hub.com:certificate:1795770000', check: 'certificate', severity: 'WARNING', since_slot: '2026-11-27T09:00:00Z', summary: 'The TLS certificate of metrics-hub.com expires in 14 days' }],
      checks: [
        { check: 'https', slot: '2026-11-29T09:29:00Z', received_at: '2026-11-29T09:29:16Z', probe_label: 'local', config_revision: 1, freshness: 'fresh', next_due: '2026-11-29T09:30:00Z',
          observations: [{ check: 'https', endpoint: 'metrics-hub.com', target: '198.51.100.77', outcome: 'PASS', reason: 'HTTP 200 with the expected marker', observed_at: '2026-11-29T09:29:05Z', evidence: { code: 200 } }] }
      ],
      expiry: {
        certificate: { outcome: 'WARNING', expires_at: '2026-12-13T09:00:00Z', days_remaining: 14, checked_at: '2026-11-29T09:00:05Z' },
        registration: { outcome: 'UNKNOWN', expires_at: null, days_remaining: null, checked_at: '2026-11-29T09:00:26Z', error: 'curl: (28) Operation timed out' }
      },
      incidents: { open: [], recent: [] }
    },
    {
      // Derived from real master/domain-backend.sh apply + show projection (no https, config_revision: null)
      domain: 'partial-probe.com', primary_endpoint: 'partial-probe.com',
      endpoints: ['partial-probe.com', 'www.partial-probe.com'],
      primary: null, freshness: 'awaiting',
      endpoint_issues: [{ check: 'tls', endpoint: 'partial-probe.com', target: '194.163.139.103', outcome: 'FAIL', reason: 'TLS handshake or certificate validation failed' }],
      last_observation: { slot: '2026-11-29T09:20:00Z', received_at: '2026-11-29T09:20:15Z', probe_label: 'local' },
      open_incidents: [],
      checks: [
        { check: 'dns', slot: '2026-11-29T09:20:00Z', received_at: '2026-11-29T09:20:15Z', probe_label: 'local', config_revision: null, freshness: 'stale', next_due: '2026-11-29T09:21:00Z',
          observations: [{ check: 'dns', endpoint: 'partial-probe.com', target: null, outcome: 'PASS', reason: '1 IPv4 and 0 IPv6 addresses', observed_at: '2026-11-29T09:20:05Z', evidence: { addresses: ['194.163.139.103'] } }] },
        { check: 'tls', slot: '2026-11-29T09:20:00Z', received_at: '2026-11-29T09:20:15Z', probe_label: 'local', config_revision: null, freshness: 'fresh', next_due: '2026-11-29T10:20:00Z',
          observations: [{ check: 'tls', endpoint: 'partial-probe.com', target: '194.163.139.103', outcome: 'FAIL', reason: 'TLS handshake or certificate validation failed', observed_at: '2026-11-29T09:20:05Z', evidence: { protocol: null, expires_at: null, days_remaining: null, error: 'verify error:num=10:certificate has expired' } }] },
        { check: 'registration', slot: '2026-11-29T09:20:00Z', received_at: '2026-11-29T09:20:15Z', probe_label: 'local', config_revision: null, freshness: 'fresh', next_due: '2026-11-30T09:20:00Z',
          observations: [{ check: 'registration', endpoint: 'partial-probe.com', target: null, outcome: 'PASS', reason: 'Registration valid for 190 days', observed_at: '2026-11-29T09:20:05Z', evidence: { expires_at: '2027-06-07T10:20:00Z', days_remaining: 190 } }] }
      ],
      expiry: {
        certificate: null,
        registration: { outcome: 'PASS', expires_at: '2027-06-07T10:20:00Z', days_remaining: 190, checked_at: '2026-11-29T09:20:05Z', error: null }
      },
      incidents: { open: [], recent: [] }
    },
    {
      domain: 'status-relay.com', primary_endpoint: 'status-relay.com', endpoints: ['status-relay.com', 'www.status-relay.com'],
      primary: { status: 'UP', reason: 'HTTP 200 with the expected marker', slot: '2026-11-29T09:28:00Z', last_success_slot: '2026-11-29T09:28:00Z', consecutive_failed: 0 },
      freshness: 'unknown', endpoint_issues: [],
      last_observation: { slot: '2026-11-29T09:28:00Z', received_at: '2026-11-29T09:28:11Z', probe_label: 'local' },
      open_incidents: [],
      checks: [
        { check: 'https', slot: '2026-11-29T09:28:00Z', received_at: '2026-11-29T09:28:11Z', probe_label: 'local', config_revision: 1, freshness: 'unknown', next_due: null,
          observations: [{ check: 'https', endpoint: 'status-relay.com', target: '198.51.100.90', outcome: 'PASS', reason: 'HTTP 200 with the expected marker', observed_at: '2026-11-29T09:28:04Z', evidence: { code: 200 } }] }
      ],
      expiry: {
        certificate: { outcome: 'PASS', expires_at: '2027-02-28T00:00:00Z', days_remaining: 91, checked_at: '2026-11-29T09:00:04Z' },
        registration: { outcome: 'PASS', expires_at: '2028-01-14T00:00:00Z', days_remaining: 411, checked_at: '2026-11-29T09:00:08Z', error: null }
      },
      incidents: { open: [], recent: [] }
    },
    {
      domain: 'vivekshyamm.com', primary_endpoint: 'vivekshyamm.com', endpoints: ['vivekshyamm.com', 'www.vivekshyamm.com'],
      primary: { status: 'UP', reason: 'HTTP 200 with the expected marker', slot: '2026-11-29T09:29:00Z', last_success_slot: '2026-11-29T09:29:00Z', consecutive_failed: 0 },
      freshness: 'fresh',
      endpoint_issues: [
        { check: 'https', endpoint: 'www.vivekshyamm.com', target: '194.163.139.103', outcome: 'BLOCKED', reason: 'TLS validation failed' },
        { check: 'tls', endpoint: 'www.vivekshyamm.com', target: '194.163.139.103', outcome: 'FAIL', reason: 'TLS handshake or certificate validation failed' },
        { check: 'mail_dns', endpoint: 'vivekshyamm.com', target: null, outcome: 'WARNING', reason: 'MX target repeats domain suffix (mail.vivekshyamm.com.vivekshyamm.com)' }
      ],
      last_observation: { slot: '2026-11-29T09:29:00Z', received_at: '2026-11-29T09:29:15Z', probe_label: 'local' },
      open_incidents: [],
      checks: [
        { check: 'dns', slot: '2026-11-29T09:29:00Z', received_at: '2026-11-29T09:29:15Z', probe_label: 'local', config_revision: 1, freshness: 'fresh', next_due: '2026-11-29T09:30:00Z',
          observations: [{ check: 'dns', endpoint: 'vivekshyamm.com', target: null, outcome: 'PASS', reason: '1 IPv4 and 0 IPv6 addresses', observed_at: '2026-11-29T09:29:03Z', evidence: { addresses: ['194.163.139.103'] } }] },
        { check: 'https', slot: '2026-11-29T09:29:00Z', received_at: '2026-11-29T09:29:15Z', probe_label: 'local', config_revision: 1, freshness: 'fresh', next_due: '2026-11-29T09:30:00Z',
          observations: [
            { check: 'https', endpoint: 'vivekshyamm.com', target: '194.163.139.103', outcome: 'PASS', reason: 'HTTP 200 with the expected marker', observed_at: '2026-11-29T09:29:05Z', evidence: { code: 200, marker_found: true } },
            { check: 'https', endpoint: 'www.vivekshyamm.com', target: '194.163.139.103', outcome: 'BLOCKED', reason: 'TLS validation failed', observed_at: '2026-11-29T09:29:05Z', evidence: { stage: 'tls', error: 'curl: (60) SSL: hostname mismatch' } }
          ] },
        { check: 'tls', slot: '2026-11-29T09:00:00Z', received_at: '2026-11-29T09:00:18Z', probe_label: 'local', config_revision: 1, freshness: 'fresh', next_due: '2026-11-29T10:00:00Z',
          observations: [
            { check: 'tls', endpoint: 'vivekshyamm.com', target: '194.163.139.103', outcome: 'PASS', reason: 'Certificate valid for 75 days', observed_at: '2026-11-29T09:00:05Z', evidence: { protocol: 'TLSv1.3', days_remaining: 75 } },
            { check: 'tls', endpoint: 'www.vivekshyamm.com', target: '194.163.139.103', outcome: 'FAIL', reason: 'TLS handshake or certificate validation failed', observed_at: '2026-11-29T09:00:05Z', evidence: { error: 'verify error:num=62:hostname mismatch' } }
          ] },
        { check: 'http', slot: '2026-11-29T09:15:00Z', received_at: '2026-11-29T09:15:10Z', probe_label: 'local', config_revision: 1, freshness: 'fresh', next_due: '2026-11-29T10:15:00Z',
          observations: [{ check: 'http', endpoint: 'vivekshyamm.com', target: '194.163.139.103', outcome: 'OBSERVED', reason: 'Plain HTTP returned 200 (redirect enforcement disabled)', observed_at: '2026-11-29T09:15:04Z', evidence: { code: 200 } }] },
        { check: 'mail_dns', slot: '2026-11-29T08:30:00Z', received_at: '2026-11-29T08:30:12Z', probe_label: 'local', config_revision: 1, freshness: 'fresh', next_due: '2026-11-29T09:30:00Z',
          observations: [{ check: 'mail_dns', endpoint: 'vivekshyamm.com', target: null, outcome: 'WARNING', reason: 'MX target repeats domain suffix (mail.vivekshyamm.com.vivekshyamm.com)', observed_at: '2026-11-29T08:30:05Z', evidence: { spf_present: true, dmarc_present: true } }] },
        { check: 'registration', slot: '2026-11-29T09:00:00Z', received_at: '2026-11-29T09:00:19Z', probe_label: 'local', config_revision: 1, freshness: 'fresh', next_due: '2026-11-30T09:00:00Z',
          observations: [{ check: 'registration', endpoint: 'vivekshyamm.com', target: null, outcome: 'PASS', reason: 'Registration valid for 330 days', observed_at: '2026-11-29T09:00:07Z', evidence: { days_remaining: 330 } }] }
      ],
      expiry: {
        certificate: { outcome: 'PASS', expires_at: '2027-02-12T10:00:00Z', days_remaining: 75, checked_at: '2026-11-29T09:00:05Z' },
        registration: { outcome: 'PASS', expires_at: '2027-10-26T08:31:31Z', days_remaining: 330, checked_at: '2026-11-29T09:00:07Z', error: null }
      },
      incidents: {
        open: [],
        recent: [
          {
            incident_id: 'vivekshyamm.com:availability:1795924200', domain: 'vivekshyamm.com', check: 'availability', condition: 'recovered',
            probe_id: 'local-1', probe_label: 'local', severity: 'CRITICAL', peak_severity: 'CRITICAL',
            expires_at: null, days_remaining: null, since_slot: '2026-11-29T03:50:00Z', opened_at: '2026-11-29T03:52:18Z',
            recovered_slot: '2026-11-29T03:55:00Z', recovered_at: '2026-11-29T03:55:16Z',
            summary: 'Primary HTTPS DOWN for 3 consecutive slots (HTTP 503)',
            evidence: [{ slot: '2026-11-29T03:50:00Z', reason: 'Expected HTTP 200, got HTTP 503' }, { slot: '2026-11-29T03:51:00Z', reason: 'Expected HTTP 200, got HTTP 503' }, { slot: '2026-11-29T03:52:00Z', reason: 'Expected HTTP 200, got HTTP 503' }],
            timeline: [
              { event: 'opened', slot: '2026-11-29T03:52:00Z', recorded_at: '2026-11-29T03:52:18Z', detail: '3 consecutive DOWN primary HTTPS slots starting 2026-11-29T03:50:00Z' },
              { event: 'recovered', slot: '2026-11-29T03:55:00Z', recorded_at: '2026-11-29T03:55:16Z', detail: 'Primary HTTPS returned UP (HTTP 200 with the expected marker)' }
            ]
          },
          {
            incident_id: 'vivekshyamm.com:certificate:1794715200', domain: 'vivekshyamm.com', check: 'certificate', condition: 'recovered',
            probe_id: 'local-1', probe_label: 'local', severity: 'WARNING', peak_severity: 'WARNING',
            expires_at: '2027-02-12T10:00:00Z', days_remaining: 90, since_slot: '2026-11-15T04:00:00Z', opened_at: '2026-11-15T04:00:19Z',
            recovered_slot: '2026-11-15T10:00:00Z', recovered_at: '2026-11-15T10:00:14Z',
            summary: 'The TLS certificate of vivekshyamm.com was renewed (90 days remaining)',
            evidence: [{ slot: '2026-11-15T04:00:00Z', reason: 'Certificate expires in 28 days' }],
            timeline: [
              { event: 'opened', slot: '2026-11-15T04:00:00Z', recorded_at: '2026-11-15T04:00:19Z', detail: 'Apex certificate below 30-day threshold (28 days remaining, WARNING)' },
              { event: 'recovered', slot: '2026-11-15T10:00:00Z', recorded_at: '2026-11-15T10:00:14Z', detail: 'Certificate renewed (90 days remaining)' }
            ]
          }
        ]
      }
    }
  ];
  return { agents, incidents, domains };
}

function createFixtureClient(initialScenario = 'normal') {
  const data = buildFixtures();
  let scenario = initialScenario;

  function checkAbort(signal) {
    if (signal && signal.aborted) {
      throw new DOMException('Aborted', 'AbortError');
    }
  }

  return {
    isFixtureMode: true,
    getScenario: () => scenario,
    setScenario: next => { scenario = next; },

    async getAgents({ limit = 4, cursor = null, signal } = {}) {
      checkAbort(signal);
      if (scenario === 'unavailable') return apiErr(503, 'state_unavailable', 'Master state cannot be read.');
      const offset = cursor === null ? 0 : decodeB64(cursor, false);
      if (offset === null) return apiErr(400, 'invalid_request', 'cursor is not valid.');
      const all = scenario === 'empty' ? [] : structuredClone(data.agents).map(a => {
        if (scenario === 'stale' && a.liveness === 'online') a.liveness = 'stale';
        return a;
      }).sort((a, b) => (a.hostname || '').localeCompare(b.hostname || ''));
      const page = all.slice(offset, offset + limit).map(({ components, recent_changes, ...s }) => s);
      const next_cursor = offset + limit < all.length ? encodeB64({ o: offset + limit }) : null;
      return { status: 200, body: { api_version: API_VERSION, agents: page, next_cursor } };
    },

    async getAgent(agentId, { changes = 20, signal } = {}) {
      checkAbort(signal);
      if (!UUID_RE.test(agentId)) return apiErr(400, 'invalid_request', 'Agent ID must be a UUID.');
      if (scenario === 'unavailable') return apiErr(503, 'state_unavailable', 'Master state cannot be read.');
      const found = scenario === 'empty' ? null : structuredClone(data.agents.find(a => a.agent_id === agentId) || null);
      if (!found) return apiErr(404, 'not_found', 'Agent not found.');
      found.recent_changes = found.recent_changes.slice(0, changes);
      return { status: 200, body: { api_version: API_VERSION, agent: found } };
    },

    async getIncidents({ condition = 'active', limit = 3, cursor = null, signal } = {}) {
      checkAbort(signal);
      if (scenario === 'unavailable' || scenario === 'incidents_503') {
        return apiErr(503, 'state_unavailable', 'Alerting incident state cannot be read.');
      }
      if (!['active', 'recovered', 'all'].includes(condition)) {
        return apiErr(400, 'invalid_request', 'condition must be active, recovered or all.');
      }
      const offset = cursor === null ? 0 : decodeB64(cursor, false);
      if (offset === null) return apiErr(400, 'invalid_request', 'cursor is not valid.');
      const all = scenario === 'empty' ? [] : data.incidents.filter(i => condition === 'all' || i.condition === condition);
      const page = all.slice(offset, offset + limit).map(({ timeline, ...row }) => row);
      const next_cursor = offset + limit < all.length ? encodeB64({ o: offset + limit }) : null;
      return { status: 200, body: { api_version: API_VERSION, incidents: page, next_cursor } };
    },

    async getIncident(incidentId, { signal } = {}) {
      checkAbort(signal);
      if (!INCIDENT_ID_RE.test(incidentId)) return apiErr(400, 'invalid_request', 'Incident ID must be 32 lowercase hex characters.');
      if (scenario === 'unavailable' || scenario === 'incidents_503') {
        return apiErr(503, 'state_unavailable', 'Alerting incident state cannot be read.');
      }
      const found = scenario === 'empty' ? null : (data.incidents.find(i => i.incident_id === incidentId) || null);
      if (!found) return apiErr(404, 'not_found', 'Incident not found.');
      return { status: 200, body: { api_version: API_VERSION, incident: structuredClone(found) } };
    },

    async getDomains({ rawQuery = '', signal } = {}) {
      checkAbort(signal);
      const parsed = parseStrictQuery(rawQuery, new Set(['limit', 'cursor']));
      if (!parsed.ok) return parsed.response;
      const lim = parseLimitParam(parsed.params, 100);
      if (!lim.ok) return lim.response;
      let afterDomain = null;
      if (Object.prototype.hasOwnProperty.call(parsed.params, 'cursor')) {
        afterDomain = decodeB64(parsed.params.cursor, true);
        if (afterDomain === null) return apiErr(400, 'invalid_request', 'cursor is not valid.');
      }
      if (scenario === 'unavailable' || scenario === 'domains_503') {
        return apiErr(503, 'state_unavailable', 'Domain state is unavailable (backend lock timeout or unreadable store).');
      }
      const src = scenario === 'empty' ? [] : data.domains;
      const ordered = [...src].sort((a, b) => a.domain.localeCompare(b.domain));
      const filtered = afterDomain !== null ? ordered.filter(d => d.domain > afterDomain) : ordered;
      const page = filtered.slice(0, lim.value);
      const next_cursor = filtered.length > lim.value ? encodeB64([page[page.length - 1].domain]) : null;
      const rows = page.map(({ domain, primary, freshness, endpoint_issues, last_observation, open_incidents }) => (
        { domain, primary, freshness, endpoint_issues, last_observation, open_incidents }
      ));
      return { status: 200, body: { api_version: API_VERSION, domains: rows, next_cursor } };
    },

    async getDomain(domainName, { rawQuery = '', signal } = {}) {
      checkAbort(signal);
      const parsed = parseStrictQuery(rawQuery, new Set());
      if (!parsed.ok) return parsed.response;
      if (!DOMAIN_RE.test(domainName)) {
        return apiErr(400, 'invalid_request', 'Domain must be a lowercase single-label .com name.');
      }
      if (scenario === 'unavailable' || scenario === 'domains_503') {
        return apiErr(503, 'state_unavailable', 'Domain state is unavailable (backend lock timeout or unreadable store).');
      }
      const src = scenario === 'empty' ? [] : data.domains;
      const found = src.find(d => d.domain === domainName) || null;
      if (!found) return apiErr(404, 'not_found', `Domain ${domainName} not found.`);
      return { status: 200, body: { api_version: API_VERSION, domain: structuredClone(found) } };
    }
  };
}

// ---------------------------------------------------------------------------
// Live same-origin GET gateway adapter (default when ?fixture is not enabled)
// ---------------------------------------------------------------------------
function createLiveClient(baseUrl = '') {
  async function getJson(path, signal) {
    let response;
    try {
      response = await fetch(`${baseUrl}${path}`, {
        method: 'GET',
        credentials: 'same-origin',
        cache: 'no-store',
        headers: { Accept: 'application/json' },
        signal
      });
    } catch (err) {
      if (err && err.name === 'AbortError') throw err;
      return apiErr(503, 'state_unavailable', 'Master panel gateway could not be reached.');
    }
    try {
      const body = await response.json();
      return { status: response.status, body };
    } catch {
      return apiErr(503, 'state_unavailable', `Gateway returned non-JSON response (HTTP ${response.status}).`);
    }
  }

  return {
    isFixtureMode: false,
    getScenario: () => 'live',
    setScenario: () => {},

    getAgents({ limit = 100, cursor = null, signal } = {}) {
      const sp = new URLSearchParams({ limit: String(limit) });
      if (cursor !== null) sp.set('cursor', cursor);
      return getJson(`/api/v1/operator/agents?${sp.toString()}`, signal);
    },
    getAgent(agentId, { changes = 20, signal } = {}) {
      const sp = new URLSearchParams({ changes: String(changes) });
      return getJson(`/api/v1/operator/agents/${encodeURIComponent(agentId)}?${sp.toString()}`, signal);
    },
    getIncidents({ condition = 'active', limit = 100, cursor = null, signal } = {}) {
      const sp = new URLSearchParams({ condition, limit: String(limit) });
      if (cursor !== null) sp.set('cursor', cursor);
      return getJson(`/api/v1/operator/incidents?${sp.toString()}`, signal);
    },
    getIncident(incidentId, { signal } = {}) {
      return getJson(`/api/v1/operator/incidents/${encodeURIComponent(incidentId)}`, signal);
    },
    getDomains({ rawQuery = '', signal } = {}) {
      return getJson(`/api/v1/operator/domains${rawQuery ? `?${rawQuery}` : ''}`, signal);
    },
    getDomain(domainName, { rawQuery = '', signal } = {}) {
      const qs = rawQuery ? `?${rawQuery}` : '';
      return getJson(`/api/v1/operator/domains/${encodeURIComponent(domainName)}${qs}`, signal);
    }
  };
}

export function createOperatorClient(options = {}) {
  const preview = options.fixture !== undefined
    ? { enabled: Boolean(options.fixture), scenario: options.scenario || 'normal' }
    : getPreviewConfig();
  if (preview.enabled) return createFixtureClient(preview.scenario);
  return createLiveClient(options.baseUrl || '');
}
