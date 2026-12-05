// InfraGuard Read-Only Master Panel Shell (Servers, Generic Incidents, Domains).
// Views depend strictly on the Operator API v1 client interface with AbortController cancellation.

import { createOperatorClient, REFERENCE_NOW_UTC } from './operator-client.js';
import { createDomainsController } from './domains.js';
import { createDomainSetupController } from './domain-setup.js';
import { createSetupPreviewClient } from './domain-setup-client.js';
import { createSetupSaveClient } from './domain-save-client.js';
import { createDomainEditClient } from './domain-edit-client.js';
import { createDomainEditController } from './domain-edit.js';
import { createDomainNotificationsClient } from './domain-notifications-client.js';
import { createDomainNotificationsController } from './domain-notifications.js';

const AGENTS_PAGE_SIZE = 4;
const INCIDENTS_PAGE_SIZE = 3;
const AGENT_JOIN_MAX_PAGES = 2;

const client = createOperatorClient();
const screen = document.getElementById('screen');
const liveStatus = document.getElementById('live-status');
const scenarioSelect = document.getElementById('scenario-select');
const fixtureControls = document.getElementById('fixture-controls');
const modePill = document.getElementById('mode-pill');
const modeDetail = document.getElementById('mode-detail');

let activeController = null;
let lastServersHash = '#/servers';
let lastIncidentsHash = '#/incidents';
let lastDomainsHash = '#/domains?limit=3';
let lastRouteKey = '';

let loadedAgents = [];
let agentsNextCursor = null;
let loadedIncidents = [];
let incidentsNextCursor = null;
let loadedIncidentsCondition = null;

function el(tag, props = {}, ...children) {
  const node = document.createElement(tag);
  for (const [key, val] of Object.entries(props)) {
    if (val === undefined || val === null || val === false) continue;
    if (key === 'class') node.className = val;
    else if (key === 'dataset') Object.assign(node.dataset, val);
    else if (key.startsWith('on') && typeof val === 'function') node.addEventListener(key.slice(2).toLowerCase(), val);
    else if (key === 'hidden' && val === true) node.hidden = true;
    else if (key === 'disabled' && val === true) node.disabled = true;
    else if (key === 'selected' && val === true) node.selected = true;
    else if (key === 'open' && val === true) node.open = true;
    else node.setAttribute(key, String(val));
  }
  for (const child of children.flat()) {
    if (child === undefined || child === null || child === false) continue;
    node.append(typeof child === 'string' ? document.createTextNode(child) : child);
  }
  return node;
}

function pill(label, cls) {
  return el('span', { class: `pill ${(cls || label || 'open').toLowerCase()}` }, label);
}

function fmtTime(iso) {
  if (!iso) return '—';
  return iso.replace('T', ' ').replace('Z', ' UTC');
}

function relTime(iso) {
  if (!iso) return 'Never';
  const base = client.isFixtureMode ? Date.parse(REFERENCE_NOW_UTC) : Date.now();
  const diffSec = Math.max(0, Math.floor((base - Date.parse(iso)) / 1000));
  if (diffSec < 60) return `${diffSec}s ago`;
  if (diffSec < 3600) return `${Math.floor(diffSec / 60)}m ago`;
  if (diffSec < 86400) return `${Math.floor(diffSec / 3600)}h ago`;
  return `${Math.floor(diffSec / 86400)}d ago`;
}

function announce(msg) {
  liveStatus.textContent = '';
  window.requestAnimationFrame(() => { liveStatus.textContent = msg; });
}

function focusHeading() {
  const h1 = screen.querySelector('#page-title');
  if (h1) {
    h1.tabIndex = -1;
    h1.focus({ preventScroll: false });
  }
}

function updateNav(navKey) {
  document.querySelectorAll('nav a[data-nav]').forEach(a => {
    if (a.dataset.nav === navKey) a.setAttribute('aria-current', 'page');
    else a.removeAttribute('aria-current');
  });
}

function safeDecode(seg) {
  try {
    return { ok: true, value: decodeURIComponent(seg) };
  } catch {
    return { ok: false, value: '' };
  }
}

function parseRoute() {
  const raw = (window.location.hash || '#/servers').replace(/^#/, '');
  const qIdx = raw.indexOf('?');
  const pathPart = qIdx === -1 ? raw : raw.slice(0, qIdx);
  const rawQuery = qIdx === -1 ? '' : raw.slice(qIdx + 1);
  const rawParts = pathPart.split('/').filter(Boolean);
  const parts = [];
  for (const seg of rawParts) {
    const dec = safeDecode(seg);
    if (!dec.ok) {
      const nav = rawParts[0] === 'domains' ? 'domains' : (rawParts[0] === 'incidents' ? 'incidents' : 'servers');
      return {
        view: 'invalid_route', nav, status: 400, code: 'invalid_request',
        message: `Malformed URL encoding in route segment "${seg}".`,
        backHref: nav === 'domains' ? lastDomainsHash : (nav === 'incidents' ? lastIncidentsHash : lastServersHash),
        backLabel: nav === 'domains' ? 'Back to Domains' : (nav === 'incidents' ? 'Back to Incidents' : 'Back to Servers')
      };
    }
    parts.push(dec.value);
  }

  const section = parts[0] || 'servers';
  if (section === 'servers' && parts.length <= 1) {
    return { view: 'servers', nav: 'servers', params: new URLSearchParams(rawQuery) };
  }
  if (section === 'servers' && parts.length === 2) {
    return { view: 'agent', nav: 'servers', id: parts[1], params: new URLSearchParams(rawQuery) };
  }
  if (section === 'incidents' && parts.length === 1) {
    return { view: 'incidents', nav: 'incidents', params: new URLSearchParams(rawQuery) };
  }
  if (section === 'incidents' && parts.length === 2) {
    return { view: 'incident', nav: 'incidents', id: parts[1] };
  }
  if (section === 'domains' && parts.length === 1) {
    const q = rawQuery || (client.isFixtureMode ? 'limit=3' : '');
    return { view: 'domains_list', nav: 'domains', rawQuery: q };
  }
  if (section === 'domains' && parts[1] === 'setup') {
    // "setup" can never be a monitored domain (not a .com name).
    if (parts.length !== 2 || rawQuery) {
      return {
        view: 'invalid_route', nav: 'domains', status: 404, code: 'not_found',
        message: 'Unknown Add domain route.', backHref: lastDomainsHash, backLabel: 'Back to Domains'
      };
    }
    return { view: 'domain_setup', nav: 'domains' };
  }
  if (section === 'domains' && parts.length >= 2) {
    if (parts[2] === 'edit') {
      if (parts.length !== 3 || rawQuery) {
        return {
          view: 'invalid_route', nav: 'domains', status: 404, code: 'not_found',
          message: 'Unknown Edit domain route.', backHref: lastDomainsHash, backLabel: 'Back to Domains'
        };
      }
      return { view: 'domain_edit', nav: 'domains', domain: parts[1] };
    }
    if (parts[2] === 'notifications') {
      if (parts.length !== 3 || rawQuery) {
        return {
          view: 'invalid_route', nav: 'domains', status: 404, code: 'not_found',
          message: 'Unknown Domain notifications route.', backHref: lastDomainsHash, backLabel: 'Back to Domains'
        };
      }
      return { view: 'domain_notifications', nav: 'domains', domain: parts[1] };
    }
    const tab = parts.length === 2 ? 'overview' : parts[2];
    if (!['overview', 'checks', 'incidents'].includes(tab)) {
      return {
        view: 'invalid_route', nav: 'domains', status: 400, code: 'invalid_request',
        message: `Unknown domain detail tab "${tab}".`,
        backHref: lastDomainsHash, backLabel: 'Back to Domains'
      };
    }
    return { view: 'domain_detail', nav: 'domains', domain: parts[1], tab, rawQuery };
  }
  return {
    view: 'invalid_route', nav: 'servers', status: 404, code: 'not_found',
    message: 'Unknown panel route.', backHref: '#/servers', backLabel: 'Back to Servers'
  };
}

function renderShellError(title, status, error, backHref, backLabel) {
  screen.removeAttribute('aria-busy');
  const is503 = status === 503;
  screen.replaceChildren(
    backHref ? el('p', {}, el('a', { class: 'link', href: backHref }, `← ${backLabel}`)) : null,
    el('h1', { id: 'page-title' }, title),
    el('div', { class: `banner ${is503 ? 'err' : 'warn'}`, role: 'alert' },
      el('div', {},
        el('strong', {}, `HTTP ${status} · ${error.code}`),
        el('p', {}, error.message),
        is503 ? el('small', {}, 'Master state cannot be read safely. Never shown as an empty list or 404.') : null
      ),
      is503
        ? el('button', { type: 'button', dataset: { action: 'retry' } }, 'Retry')
        : el('a', { class: 'btn primary', href: backHref || '#/servers' }, backLabel || 'Return to Servers')
    )
  );
  announce(`Error ${status}: ${error.message}`);
  focusHeading();
}

// ---------------------------------------------------------------------------
// Shell View 1: Servers (Fleet) — GET /api/v1/operator/agents
// ---------------------------------------------------------------------------
async function renderServers(params, appendPage, signal) {
  lastServersHash = window.location.hash || '#/servers';
  const cursor = appendPage ? agentsNextCursor : null;
  const res = await client.getAgents({ limit: AGENTS_PAGE_SIZE, cursor, signal });
  if (res.status !== 200) {
    renderShellError('Servers', res.status, res.body.error);
    return;
  }
  loadedAgents = appendPage ? loadedAgents.concat(res.body.agents) : res.body.agents;
  agentsNextCursor = res.body.next_cursor;
  screen.removeAttribute('aria-busy');

  const q = (params.get('q') || '').trim().toLowerCase();
  const livenessFilter = params.get('liveness') || 'all';
  const count = s => loadedAgents.filter(a => a.liveness === s).length;
  const filtered = loadedAgents.filter(a => {
    const okQ = !q || `${a.hostname || ''} ${a.agent_id}`.toLowerCase().includes(q);
    const okL = livenessFilter === 'all' || a.liveness === livenessFilter;
    return okQ && okL;
  });

  const tbody = el('tbody', { role: 'rowgroup' });
  if (!filtered.length) {
    tbody.append(el('tr', { role: 'row' }, el('td', { colspan: '5', class: 'muted' }, loadedAgents.length ? 'No loaded servers match filters.' : 'No Agents enrolled yet.')));
  } else {
    for (const a of filtered) {
      tbody.append(el('tr', { role: 'row' },
        el('td', { role: 'cell', 'data-label': 'Server' },
          el('a', { class: 'link', href: `#/servers/${encodeURIComponent(a.agent_id)}` }, a.hostname || a.agent_id),
          el('span', { class: 'mobile-meta' }, `v${a.agent_version || 'unknown'} · ${a.highest_severity}`)
        ),
        el('td', { role: 'cell', 'data-label': 'Liveness' }, pill(a.liveness)),
        el('td', { role: 'cell', 'data-label': 'Version', class: 'hide-mobile mono' }, a.agent_version || 'unknown'),
        el('td', { role: 'cell', 'data-label': 'Last seen', class: 'tabular' }, a.last_seen ? `${fmtTime(a.last_seen)} (${relTime(a.last_seen)})` : 'Never seen'),
        el('td', { role: 'cell', 'data-label': 'Severity', class: 'hide-mobile' }, pill(a.highest_severity))
      ));
    }
  }

  const pager = el('div', { class: 'footer-pager' },
    el('span', {}, `Showing ${filtered.length} of ${loadedAgents.length} loaded Agents${agentsNextCursor ? ' (more pages available)' : ' (end of list)'}`),
    agentsNextCursor ? el('button', { type: 'button', class: 'primary', onClick: () => runRoute({ append: 'servers' }) }, 'Load next page') : null
  );

  screen.replaceChildren(
    el('div', { class: 'heading' },
      el('div', {}, el('h1', { id: 'page-title' }, 'Servers'), el('p', { class: 'muted mono' }, 'GET /api/v1/operator/agents'))
    ),
    el('div', { class: 'stats', 'aria-label': 'Loaded fleet counts' },
      el('div', { class: 'card stat-card' }, el('span', { class: 'muted' }, 'Online'), el('strong', {}, String(count('online')))),
      el('div', { class: 'card stat-card' }, el('span', { class: 'muted' }, 'Stale'), el('strong', {}, String(count('stale')))),
      el('div', { class: 'card stat-card' }, el('span', { class: 'muted' }, 'Offline'), el('strong', {}, String(count('offline')))),
      el('div', { class: 'card stat-card' }, el('span', { class: 'muted' }, 'Never seen / Unknown'), el('strong', {}, String(count('never_seen') + count('unknown'))))
    ),
    el('div', { class: 'card', style: 'padding:0;overflow:hidden' },
      el('div', { class: 'table-wrap' },
        el('table', { class: 'responsive-table', role: 'table' },
          el('thead', { role: 'rowgroup' },
            el('tr', { role: 'row' },
              el('th', { scope: 'col', role: 'columnheader' }, 'Server'),
              el('th', { scope: 'col', role: 'columnheader' }, 'Liveness'),
              el('th', { scope: 'col', role: 'columnheader', class: 'hide-mobile' }, 'Version'),
              el('th', { scope: 'col', role: 'columnheader' }, 'Last seen'),
              el('th', { scope: 'col', role: 'columnheader', class: 'hide-mobile' }, 'Severity')
            )
          ),
          tbody
        )
      ),
      pager
    )
  );
  announce(`Servers view loaded: ${filtered.length} shown.`);
  if (!appendPage) focusHeading();
}

async function renderAgentDetail(agentId, params, signal) {
  const rawChanges = params.get('changes');
  const changes = rawChanges && /^[0-9]{1,3}$/.test(rawChanges) ? Number(rawChanges) : 20;
  const res = await client.getAgent(agentId, { changes, signal });
  if (res.status !== 200) {
    renderShellError('Server detail', res.status, res.body.error, lastServersHash, 'Back to Servers');
    return;
  }
  const agent = res.body.agent;

  // Bounded join on GET /incidents?condition=active
  const matched = [];
  let joinErr = null;
  let cursor = null;
  for (let p = 0; p < AGENT_JOIN_MAX_PAGES; p += 1) {
    const ir = await client.getIncidents({ condition: 'active', limit: INCIDENTS_PAGE_SIZE, cursor, signal });
    if (ir.status !== 200) { joinErr = ir; break; }
    for (const inc of ir.body.incidents) {
      if (inc.agent_id === agent.agent_id) matched.push(inc);
    }
    cursor = ir.body.next_cursor;
    if (!cursor) break;
  }

  screen.removeAttribute('aria-busy');
  screen.replaceChildren(
    el('p', {}, el('a', { class: 'link', href: lastServersHash }, '← Back to Servers')),
    el('div', { class: 'heading' },
      el('div', {}, el('h1', { id: 'page-title' }, agent.hostname || agent.agent_id), el('p', { class: 'muted mono' }, agent.agent_id)),
      el('div', { class: 'actions' }, pill(agent.liveness), pill(`Severity: ${agent.highest_severity}`, agent.highest_severity))
    ),
    el('section', { class: 'card', style: 'margin-top:14px' },
      el('h2', {}, 'Active incidents on this server'),
      joinErr
        ? el('div', { class: 'banner err', role: 'alert' }, `Active incidents unavailable (HTTP ${joinErr.status} · ${joinErr.body.error.code})`)
        : (matched.length
            ? el('ul', { class: 'issue-list' }, ...matched.map(inc =>
                el('li', {}, el('a', { class: 'link', href: `#/incidents/${encodeURIComponent(inc.incident_id)}` }, inc.summary || inc.component), ' ', pill(inc.severity), ' ', pill(inc.lifecycle))
              ))
            : el('p', { class: 'muted' }, 'No active incidents found for this Agent.'))
    )
  );
  announce(`Server detail loaded for ${agent.hostname || agent.agent_id}.`);
  focusHeading();
}

// ---------------------------------------------------------------------------
// Shell View 2: Generic Incidents — GET /api/v1/operator/incidents
// ---------------------------------------------------------------------------
async function renderIncidents(params, appendPage, signal) {
  lastIncidentsHash = window.location.hash || '#/incidents';
  const condition = params.get('condition') || 'active';
  const reset = !appendPage || loadedIncidentsCondition !== condition;
  const res = await client.getIncidents({ condition, limit: INCIDENTS_PAGE_SIZE, cursor: reset ? null : incidentsNextCursor, signal });
  if (res.status !== 200) {
    renderShellError('Incidents', res.status, res.body.error);
    return;
  }
  loadedIncidents = reset ? res.body.incidents : loadedIncidents.concat(res.body.incidents);
  incidentsNextCursor = res.body.next_cursor;
  loadedIncidentsCondition = condition;
  screen.removeAttribute('aria-busy');

  const condSelect = el('select', {
    id: 'inc-condition',
    'aria-label': 'Filter incidents by condition',
    onChange: ev => {
      const next = ev.target.value === 'active' ? '#/incidents' : `#/incidents?condition=${encodeURIComponent(ev.target.value)}`;
      window.location.hash = next;
    }
  },
    el('option', { value: 'active', selected: condition === 'active' }, 'Condition: Active'),
    el('option', { value: 'recovered', selected: condition === 'recovered' }, 'Condition: Recovered'),
    el('option', { value: 'all', selected: condition === 'all' }, 'Condition: All')
  );

  const tbody = el('tbody', { role: 'rowgroup' });
  if (!loadedIncidents.length) {
    tbody.append(el('tr', { role: 'row' }, el('td', { colspan: '5', class: 'muted' }, `No generic incidents for condition=${condition}.`)));
  } else {
    for (const inc of loadedIncidents) {
      tbody.append(el('tr', { role: 'row' },
        el('td', { role: 'cell', 'data-label': 'Problem' }, el('a', { class: 'link', href: `#/incidents/${encodeURIComponent(inc.incident_id)}` }, inc.summary || inc.component)),
        el('td', { role: 'cell', 'data-label': 'Server' }, inc.agent_id === 'master' ? el('strong', {}, 'Master') : el('a', { class: 'link', href: `#/servers/${encodeURIComponent(inc.agent_id)}` }, inc.hostname || inc.agent_id)),
        el('td', { role: 'cell', 'data-label': 'Severity' }, pill(inc.severity)),
        el('td', { role: 'cell', 'data-label': 'Condition / Lifecycle' }, el('div', { class: 'pill-row' }, pill(inc.condition), pill(inc.lifecycle))),
        el('td', { role: 'cell', 'data-label': 'Started', class: 'hide-mobile tabular' }, fmtTime(inc.condition_since))
      ));
    }
  }

  screen.replaceChildren(
    el('div', { class: 'heading' },
      el('div', {}, el('h1', { id: 'page-title' }, 'Incidents'), el('p', { class: 'muted mono' }, `GET /api/v1/operator/incidents?condition=${condition}`))
    ),
    el('div', { class: 'banner info', role: 'note' },
      el('div', {}, el('strong', {}, 'Agent & Master incidents only. '), 'Domain monitoring incidents are excluded from generic Incidents and shown under ', el('a', { class: 'link', href: lastDomainsHash }, 'Domains'), '.')
    ),
    el('div', { class: 'controls' }, condSelect),
    el('div', { class: 'card', style: 'padding:0;overflow:hidden' },
      el('div', { class: 'table-wrap' },
        el('table', { class: 'responsive-table', role: 'table' },
          el('thead', { role: 'rowgroup' },
            el('tr', { role: 'row' },
              el('th', { scope: 'col', role: 'columnheader' }, 'Problem'),
              el('th', { scope: 'col', role: 'columnheader' }, 'Server'),
              el('th', { scope: 'col', role: 'columnheader' }, 'Severity'),
              el('th', { scope: 'col', role: 'columnheader' }, 'Condition / Lifecycle'),
              el('th', { scope: 'col', role: 'columnheader', class: 'hide-mobile' }, 'Started')
            )
          ),
          tbody
        )
      ),
      el('div', { class: 'footer-pager' },
        el('span', {}, `Showing ${loadedIncidents.length} loaded incidents${incidentsNextCursor ? ' (more pages available)' : ' (end of list)'}`),
        incidentsNextCursor ? el('button', { type: 'button', class: 'primary', onClick: () => runRoute({ append: 'incidents' }) }, 'Load next page') : null
      )
    )
  );
  announce(`Incidents view loaded: ${loadedIncidents.length} shown.`);
  if (!appendPage) focusHeading();
}

async function renderIncidentDetail(incidentId, signal) {
  const res = await client.getIncident(incidentId, { signal });
  if (res.status !== 200) {
    renderShellError('Incident detail', res.status, res.body.error, lastIncidentsHash, 'Back to Incidents');
    return;
  }
  const inc = res.body.incident;
  screen.removeAttribute('aria-busy');
  screen.replaceChildren(
    el('p', {}, el('a', { class: 'link', href: lastIncidentsHash }, '← Back to Incidents')),
    el('div', { class: 'heading' },
      el('div', {}, el('h1', { id: 'page-title' }, inc.summary || inc.component), el('p', { class: 'muted mono' }, `Incident ${inc.incident_id} · Rev ${inc.revision}`)),
      el('div', { class: 'actions' }, pill(inc.severity), pill(inc.condition), pill(inc.lifecycle))
    ),
    inc.condition === 'active' && inc.lifecycle === 'closed'
      ? el('div', { class: 'banner warn', role: 'status' }, `Closed while active: ${inc.close_reason || 'Problem still active on server.'}`)
      : null,
    el('section', { class: 'card', style: 'margin-top:14px' },
      el('h2', {}, 'Timeline'),
      el('ul', { class: 'timeline' }, ...inc.timeline.map(ev => el('li', {}, el('strong', {}, ev.event), el('span', { class: 'mono' }, fmtTime(ev.at)))))
    )
  );
  announce(`Incident detail loaded: ${inc.summary || inc.incident_id}.`);
  focusHeading();
}

// ---------------------------------------------------------------------------
// Domains integration & main navigation loop (with AbortController)
// ---------------------------------------------------------------------------
// Save and the configured-domains read exist only on the authenticated panel; in the
// ?fixture preview and the read-only harness they answer "not available".
const saveClient = createSetupSaveClient({ fixture: client.isFixtureMode });
const editClient = createDomainEditClient({ fixture: client.isFixtureMode });
const notifyClient = createDomainNotificationsClient({ fixture: client.isFixtureMode });

async function afterDomainWrite(result, onView, action, quietMsg) {
  let observed = domains.isObserved(result.domain);
  if (!observed && onView) {
    try { observed = (await client.getDomain(result.domain, {})).status === 200; } catch { observed = false; }
  }
  domains.noteSaved({ ...result, action }, { filterList: !observed });
  if (onView) {
    window.location.hash = observed ? `#/domains/${encodeURIComponent(result.domain)}` : (lastDomainsHash = '#/domains?limit=100');
  } else {
    announce(quietMsg);
  }
}

const domainEdit = createDomainEditController({
  editClient,
  saveClient,
  onEdited: (result, onView) => afterDomainWrite(result, onView, 'updated', `${result.domain} schedules updated (revision ${result.revision}).`),
  el, pill, announce, screen,
  getLastDomainsHash: () => lastDomainsHash
});

const domainNotifications = createDomainNotificationsController({
  notifyClient,
  onSaved: (result, onView) => afterDomainWrite(result, onView, 'notifications', `${result.domain} notification preferences saved (revision ${result.revision}).`),
  el, pill, announce, screen,
  getLastDomainsHash: () => lastDomainsHash
});

const domainSetup = createDomainSetupController({
  previewClient: createSetupPreviewClient({
    fixture: client.isFixtureMode, getScenario: () => client.getScenario(), nowIso: REFERENCE_NOW_UTC
  }),
  saveClient,
  // saved or duplicate: back to the searchable Domains list (100 per page, so the new
  // configured row fits on one page), filtered to the new domain.
  onSaved: (result, onWizard) => {
    domains.noteSaved(result);
    if (onWizard) {
      lastDomainsHash = '#/domains?limit=100';
      window.location.hash = lastDomainsHash;
    } else {
      announce(`${result.domain} saved. It is listed on Domains.`);
    }
  },
  el, pill, announce, screen,
  getLastDomainsHash: () => lastDomainsHash
});

const domains = createDomainsController({
  client, saveClient, el, pill, fmtTime, announce, screen,
  getLastDomainsHash: () => lastDomainsHash,
  setLastDomainsHash: h => { lastDomainsHash = h; },
  hasSetupDraft: () => domainSetup.hasDraft(),
  hasEditDraft: domain => domainEdit.hasDraft(domain),
  hasNotifyDraft: domain => domainNotifications.hasDraft(domain)
});

async function runRoute({ append = null } = {}) {
  if (activeController) activeController.abort();
  activeController = new AbortController();
  const { signal } = activeController;

  const route = parseRoute();
  const routeKey = ['domain_detail', 'domain_edit', 'domain_notifications'].includes(route.view)
    ? `${route.view}:${route.domain}` : route.view;
  const sameDomain = route.view === 'domain_detail' && routeKey === lastRouteKey;
  lastRouteKey = routeKey;
  updateNav(route.nav);

  try {
    if (route.view === 'invalid_route') {
      renderShellError('Invalid route', route.status, { code: route.code, message: route.message }, route.backHref, route.backLabel);
    } else if (route.view === 'servers') {
      await renderServers(route.params, append === 'servers', signal);
    } else if (route.view === 'agent') {
      await renderAgentDetail(route.id, route.params, signal);
    } else if (route.view === 'incidents') {
      await renderIncidents(route.params, append === 'incidents', signal);
    } else if (route.view === 'incident') {
      await renderIncidentDetail(route.id, signal);
    } else if (route.view === 'domains_list') {
      const outcome = await domains.renderList(route.rawQuery, signal);
      if (outcome && outcome.focusTarget === 'heading') focusHeading();
    } else if (route.view === 'domain_setup') {
      const outcome = domainSetup.render(signal);
      if (outcome && outcome.focusTarget === 'heading') focusHeading();
    } else if (route.view === 'domain_edit') {
      const outcome = await domainEdit.render(route.domain, signal);
      if (outcome && outcome.focusTarget === 'heading') focusHeading();
    } else if (route.view === 'domain_notifications') {
      const outcome = await domainNotifications.render(route.domain, signal);
      if (outcome && outcome.focusTarget === 'heading') focusHeading();
    } else if (route.view === 'domain_detail') {
      const outcome = await domains.renderDetail(route.domain, route.tab, route.rawQuery, sameDomain, signal);
      if (outcome && outcome.focusTarget === 'heading') focusHeading();
      else if (outcome && outcome.focusTarget && outcome.focusTarget.id) {
        const target = document.getElementById(outcome.focusTarget.id);
        if (target) target.focus();
      }
    }
  } catch (err) {
    if (err && err.name === 'AbortError') return;
    renderShellError('Unexpected error', 503, { code: 'state_unavailable', message: 'Failed to render view.' });
  }
}

if (client.isFixtureMode) {
  fixtureControls.hidden = false;
  scenarioSelect.value = client.getScenario();
  modePill.textContent = 'Fixture preview · Read-only';
  modeDetail.textContent = 'Explicit ?fixture preview mode · Operator API v1';
  scenarioSelect.addEventListener('change', () => {
    client.setScenario(scenarioSelect.value);
    domains.resetPaginationMemory();
    runRoute();
  });
}

window.addEventListener('hashchange', () => runRoute());
document.getElementById('refresh-btn').addEventListener('click', () => runRoute());
document.addEventListener('click', ev => {
  if (ev.target.closest('button[data-action="retry"]')) runRoute();
});

if (!window.location.hash) window.history.replaceState(null, '', '#/servers');
runRoute();
