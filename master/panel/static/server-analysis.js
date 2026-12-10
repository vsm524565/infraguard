// Review server (optional step of Add Server): paste an infraguard.server-analysis document built from a
// DSSA analysis, review it, and (if it is ready) use its operating system for the existing enrollment form.
// Backend: POST /api/v1/panel/onboarding/analysis/preview (read-only; docs/architecture/server-analysis.md).
// Nothing is discovered, installed or sent to the Master from here; enrollment creation and polling stay in
// add-server.js unchanged. Messages are chosen from codes; no server text is rendered.

import { csrfHeaders, safeText } from './domain-setup-client.js';

export const PREVIEW_PATH = '/api/v1/panel/onboarding/analysis/preview';
export const MAX_ANALYSIS_BYTES = 65536;
const CODE_RE = /^[a-z_]{1,40}$/;
const FAMILIES = { ubuntu: 'Ubuntu', debian: 'Debian', almalinux: 'AlmaLinux' };
// InfraGuard never verifies ownership: the best tier is what the source reported, and verified is always false.
const TIERS = new Set(['reported_confirmed', 'inferred', 'unknown']);
const TIER_LABEL = { reported_confirmed: 'Reported confirmed · not verified by InfraGuard', inferred: 'Inferred · unverified', unknown: 'Unknown' };
const ATTRIBUTION_TEXT = { reported_by_source: 'attribution reported by the source', inferred_from_unit_and_port: 'inferred from the active service and a listener on port 80/443', none: 'no attribution' };
const ROLES = new Set(['web', 'panel', 'other']);

const NOTE_TEXT = {
  unsupported_os: 'This operating system is not supported by the Agent installer (Ubuntu, Debian or AlmaLinux).',
  unsupported_package_manager: 'The Agent installer needs apt-get, dnf or yum.',
  systemd_missing: 'The Agent runs as a systemd service; systemd was not found.',
  package_manager_mismatch: 'The package manager is unusual for this operating system.',
  release_not_exercised: 'The installer has no release check, but the pilot was not exercised on this release.',
  no_active_web_server: 'No active web server was reported.',
  multiple_web_servers: 'More than one web server is active.',
  web_server_ambiguous: 'The active web server cannot be told apart from the others.',
  web_server_ownership_inferred: 'Which process holds ports 80/443 is not proven; the web server is inferred from its active service.',
  web_server_ownership_unknown: 'No listener on 80/443 is attributed to this web server.',
  web_server_path_differs: 'The service runs a different binary than the one found on the path.',
  web_port_other_owner: 'Port 80 or 443 is attributed to a different service.',
  no_web_listener: 'Nothing listens on port 80 or 443.',
  ownership_unverified: 'InfraGuard does not verify which process holds a port; this comes from the pasted analysis.',
  owner_executable_mismatch: 'A listener names the service but a different executable than the service runs.',
  owner_executable_unverifiable: 'A confirmed claim has no executable to compare with the service.',
  confirmed_claim_demoted: 'A reported ownership claim was not accepted because the report contradicts itself or is not checkable.',
  competing_web_server: 'Another web server is also active and could hold the port.',
  competing_listener_owner: 'Another listener on the same port names a different executable.'
};
const REFUSAL_TEXT = {
  invalid_analysis: 'The analysis is not in the documented format. Nothing was reviewed.',
  invalid_request: 'The request was not accepted. Check the text and try again.',
  analysis_failed: 'The review did not finish. Try again.',
  unauthenticated: 'Your panel session ended. Sign in again to continue.',
  csrf_failed: 'The panel form token is not valid. Reload the page and try again.',
  forbidden: 'The panel rejected this request. Reload and sign in again if needed.'
};

const text = (v, max = 120) => (typeof v === 'string' ? safeText(v).slice(0, max) : null);
const notes = list => (Array.isArray(list) ? list.slice(0, 20)
  .filter(n => n && typeof n.code === 'string' && CODE_RE.test(n.code)).map(n => n.code) : null);

// 'review' {...} | 'refused' {status, code, problems} | 'invalid' | 'network'
export function readReview(status, body) {
  const data = body && body.api_version === '1' && body.analysis && typeof body.analysis === 'object' ? body.analysis : null;
  if (status === 200 && data && data.valid === true && data.review && typeof data.review === 'object') {
    const r = data.review;
    const blockers = notes(r.blockers);
    const warnings = notes(r.warnings);
    const family = r.os && typeof r.os.family === 'string' && Object.hasOwn(FAMILIES, r.os.family) ? r.os.family : null;
    if (blockers && warnings && typeof r.ready === 'boolean' && Array.isArray(r.listeners) && r.listeners.length <= 200
        && (r.ready ? family !== null && r.enrollment && r.enrollment.os === family : r.enrollment === null)) {
      const wsRaw = r.web_server && typeof r.web_server === 'object' ? r.web_server : null;
      // A review that claims verification is not understood: InfraGuard does not verify.
      if ((wsRaw && wsRaw.verified !== false) || r.listeners.some(l => l && l.verified !== false)) return { kind: 'invalid', status };
      const ws = wsRaw && TIERS.has(wsRaw.confidence) && Object.hasOwn(ATTRIBUTION_TEXT, wsRaw.attribution) ? {
        name: text(r.web_server.name, 40), version: text(r.web_server.version, 80), unit: text(r.web_server.unit, 100),
        exe: text(r.web_server.exe, 200), confidence: r.web_server.confidence, attribution: r.web_server.attribution,
        ports: Array.isArray(r.web_server.ports) ? r.web_server.ports.filter(Number.isInteger).slice(0, 8) : []
      } : null;
      const listeners = r.listeners.filter(l => l && Number.isInteger(l.port) && TIERS.has(l.confidence) && ROLES.has(l.role))
        .map(l => ({ port: l.port, bind: text(l.bind, 64), role: l.role, owner: text(l.owner, 200), confidence: l.confidence }));
      return {
        kind: 'review', ready: r.ready, family, label: text(r.label, 64),
        osVersion: text(r.os && r.os.version_id, 32), packageManager: text(r.package_manager, 32),
        panels: Array.isArray(r.panels) ? r.panels.slice(0, 8).map(p => text(p, 32)) : [],
        blockers, warnings, webServer: ws, listeners
      };
    }
  }
  const err = body && body.error;
  if (!err || typeof err.code !== 'string' || !CODE_RE.test(err.code)) return { kind: 'invalid', status };
  const problems = data && Array.isArray(data.problems) ? data.problems.slice(0, 20).map(p => safeText(p)) : [];
  return { kind: 'refused', status, code: err.code, problems };
}

async function exchange(raw, signal) {
  let response;
  try {
    response = await fetch(PREVIEW_PATH, {
      method: 'POST', mode: 'same-origin', credentials: 'same-origin', cache: 'no-store', redirect: 'error', signal,
      headers: { Accept: 'application/json', 'Content-Type': 'application/json', ...csrfHeaders() },
      body: `{"analysis":${raw}}`
    });
  } catch (err) {
    if (err && err.name === 'AbortError') throw err;
    return { kind: 'network' };
  }
  let body = null;
  try { body = await response.json(); } catch (err) { if (err && err.name === 'AbortError') throw err; }
  return readReview(response.status, body);
}

// onChange({ kind: 'none' | 'blocked' | 'ready', family? }) tells the enrollment form what the review decided.
export function createServerReview({ el, pill, announce, signal, onChange }) {
  let input = '';
  let result = null;
  let applied = false;
  let busy = false;
  const root = el('details', { class: 'card stack', id: 'server-review' },
    el('summary', {}, 'Review a server first (optional)'));
  const body = el('div', { class: 'stack' });
  root.append(body);

  const confidence = tier => pill(TIER_LABEL[tier], tier === 'reported_confirmed' ? 'live' : tier === 'inferred' ? 'warning' : 'awaiting');
  const say = message => { announce(message); };

  async function run() {
    let parsed;
    try {
      if (new TextEncoder().encode(input).length > MAX_ANALYSIS_BYTES) throw new Error('size');
      parsed = JSON.parse(input);
      if (!parsed || typeof parsed !== 'object' || Array.isArray(parsed)) throw new Error('shape');
    } catch {
      result = { kind: 'local', message: 'The text is not one JSON object of at most 64 KiB.' };
      applied = false; onChange({ kind: 'none' }); draw(); return;
    }
    busy = true; applied = false; onChange({ kind: 'none' }); draw();
    try { result = await exchange(JSON.stringify(parsed), signal); } catch { return; }
    busy = false;
    if (result.kind === 'review' && !result.ready) onChange({ kind: 'blocked' });
    draw();
    say(result.kind === 'review' ? (result.ready ? 'Review finished. The server can be enrolled.' : 'Review finished. Enrollment is blocked.')
      : 'The review did not complete.');
  }

  function clear() {
    input = ''; result = null; applied = false; onChange({ kind: 'none' }); draw();
  }

  function render() {
    const r = result;
    if (!r) return [];
    if (r.kind === 'local') return [el('p', { class: 'banner err', role: 'status' }, r.message)];
    if (r.kind !== 'review') {
      return [el('p', { class: 'banner err', role: 'status' }, r.kind === 'refused' ? (REFUSAL_TEXT[r.code] || 'The review was refused.')
        : r.kind === 'network' ? 'The panel could not be reached.' : 'The panel answer was not understood.'),
      ...(r.kind === 'refused' ? r.problems.map(p => el('p', { class: 'muted mono' }, p)) : [])];
    }
    const out = [
      el('p', { class: `banner ${r.ready ? 'info' : 'err'}`, role: 'status', id: 'review-verdict' },
        r.ready ? 'Ready: nothing blocks enrolling this server.' : 'Blocked: this server cannot be enrolled as described.'),
      el('dl', { class: 'onboarding-details' },
        el('dt', {}, 'Server'), el('dd', {}, r.label || '—'),
        el('dt', {}, 'Operating system'), el('dd', {}, `${r.family ? FAMILIES[r.family] : 'Unsupported'}${r.osVersion ? ` ${r.osVersion}` : ''}`),
        el('dt', {}, 'Package manager'), el('dd', {}, r.packageManager || '—'),
        el('dt', {}, 'Control panel'), el('dd', {}, r.panels.length ? r.panels.join(', ') : 'none detected'))
    ];
    if (r.blockers.length) out.push(el('h3', {}, 'Blockers'), el('ul', { id: 'review-blockers' }, r.blockers.map(c => el('li', {}, NOTE_TEXT[c] || 'A blocker was reported.'))));
    if (r.warnings.length) out.push(el('h3', {}, 'Notes'), el('ul', { id: 'review-warnings' }, r.warnings.map(c => el('li', {}, NOTE_TEXT[c] || 'A note was reported.'))));
    out.push(el('h3', {}, 'Active web server'), el('p', { class: 'muted', id: 'review-unverified' }, 'Evidence shown here is what the pasted analysis reports or what is inferred from it. InfraGuard does not verify which process holds a port.'));
    out.push(r.webServer ? el('p', { id: 'review-web' }, `${r.webServer.name || ''} ${r.webServer.version || ''} · service ${r.webServer.unit || 'unknown'} · binary ${r.webServer.exe || 'unknown'} · ports ${r.webServer.ports.join(', ') || 'none attributed'} · ${ATTRIBUTION_TEXT[r.webServer.attribution]} `, confidence(r.webServer.confidence))
      : el('p', { class: 'muted', id: 'review-web' }, 'Not identified.'));
    if (r.listeners.length) {
      out.push(el('div', { class: 'table-wrap' }, el('table', { role: 'table', 'aria-label': 'Listening ports' },
        el('thead', {}, el('tr', {}, ['Port', 'Address', 'Role', 'Owner', 'Evidence'].map(h => el('th', {}, h)))),
        el('tbody', {}, r.listeners.map(l => el('tr', { role: 'row' },
          el('td', { 'data-label': 'Port' }, String(l.port)), el('td', { 'data-label': 'Address' }, l.bind || ''),
          el('td', { 'data-label': 'Role' }, l.role), el('td', { 'data-label': 'Owner' }, l.owner || 'not reported'),
          el('td', { 'data-label': 'Evidence' }, confidence(l.confidence))))))));
    }
    out.push(el('p', { class: 'muted' }, 'This review only reads the pasted analysis. Nothing is installed, and no Agent is created until you create an enrollment session below.'));
    if (r.ready) {
      out.push(el('button', { type: 'button', class: 'btn primary', id: 'review-use', disabled: applied || null, onClick: () => {
        applied = true; onChange({ kind: 'ready', family: r.family }); draw(); say(`Operating system set to ${FAMILIES[r.family]} from the review.`);
      } }, applied ? `Using ${FAMILIES[r.family]}` : `Use ${FAMILIES[r.family]} for enrollment`));
    } else {
      out.push(el('p', { class: 'muted' }, 'Creating a session is disabled while this review is blocked. Clear the review to continue manually.'));
    }
    return out;
  }

  function draw() {
    const area = el('textarea', { id: 'review-input', rows: '8', class: 'mono', spellcheck: 'false', autocomplete: 'off',
      'aria-describedby': 'review-hint', onInput: ev => { input = ev.target.value; } }, input);
    body.replaceChildren(
      el('div', { class: 'field' }, el('label', { for: 'review-input' }, 'Server analysis (JSON)'), area,
        el('p', { class: 'muted', id: 'review-hint' }, 'An infraguard.server-analysis document made from a DSSA analysis: system, package manager, services and listening ports. No credentials belong here. Up to 64 KiB.')),
      el('div', { class: 'inline-actions' },
        el('button', { type: 'button', class: 'btn', id: 'review-run', disabled: busy || null, onClick: () => void run() }, 'Review server'),
        result ? el('button', { type: 'button', class: 'btn', id: 'review-clear', onClick: clear }, 'Clear review') : null),
      ...render());
  }
  draw();
  return { element: root };
}
