// InfraGuard Master Panel Shell (Servers, Generic Incidents, Domains).
// Views depend strictly on the Operator API v1 client interface with AbortController cancellation.

import { createOperatorClient, REFERENCE_NOW_UTC } from './operator-client.js';
import { createAddServerController, isOnboardingSessionId } from './add-server.js';
import { createServersController, parseServersQuery, parseAgentDetailQuery } from './servers.js';
import { createMasterStatusController } from './master-status.js';
import { createDomainsController } from './domains.js';
import { createDomainSetupController } from './domain-setup.js';
import { createDomainImportController } from './domain-import.js';
import { createImportClient } from './domain-import-client.js';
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
let currentView = 'servers';
let lastServersHash = '#/servers';
let lastIncidentsHash = '#/incidents';
let lastDomainsHash = '#/domains?limit=3';
let lastRouteKey = '';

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
      const nav = rawParts[0] === 'domains' ? 'domains'
        : (rawParts[0] === 'incidents' ? 'incidents'
          : ((rawParts[0] === 'notifications' || rawParts[0] === 'master') ? 'master' : 'servers'));
      return {
        view: 'invalid_route', nav, status: 400, code: 'invalid_request',
        message: `Malformed URL encoding in route segment "${seg}".`,
        backHref: nav === 'domains' ? lastDomainsHash
          : (nav === 'incidents' ? lastIncidentsHash : (nav === 'master' ? '#/notifications' : lastServersHash)),
        backLabel: nav === 'domains' ? 'Back to Domains'
          : (nav === 'incidents' ? 'Back to Incidents' : (nav === 'master' ? 'Open Notifications' : 'Back to Servers'))
      };
    }
    parts.push(dec.value);
  }

  const section = parts[0] || 'servers';
  if (section === 'servers' && parts.length <= 1) {
    const parsed = parseServersQuery(rawQuery);
    if (!parsed.ok) {
      return {
        view: 'invalid_route', nav: 'servers', status: 400, code: 'invalid_request',
        message: parsed.message, backHref: lastServersHash, backLabel: 'Back to Servers'
      };
    }
    return { view: 'servers', nav: 'servers', filter: parsed };
  }
  if (section === 'servers' && parts[1] === 'add') {
    if (!rawQuery && (parts.length === 2 || (parts.length === 3 && isOnboardingSessionId(parts[2])))) {
      return { view: 'add_server', nav: 'servers', sessionId: parts[2] };
    }
    return {
      view: 'invalid_route', nav: 'servers', status: 404, code: 'not_found',
      message: 'Unknown enrollment session route.', backHref: lastServersHash, backLabel: 'Back to Servers'
    };
  }
  if (section === 'servers' && parts.length === 2) {
    const parsed = parseAgentDetailQuery(rawQuery);
    if (!parsed.ok) {
      return {
        view: 'invalid_route', nav: 'servers', status: 400, code: 'invalid_request',
        message: parsed.message, backHref: lastServersHash, backLabel: 'Back to Servers'
      };
    }
    return { view: 'agent', nav: 'servers', id: parts[1], changes: parsed.changes };
  }
  if (section === 'servers' && parts.length > 2) {
    return {
      view: 'invalid_route', nav: 'servers', status: 404, code: 'not_found',
      message: 'Unknown Server route.', backHref: lastServersHash, backLabel: 'Back to Servers'
    };
  }
  if (section === 'notifications' || section === 'master') {
    if (parts.length !== 1) {
      return {
        view: 'invalid_route', nav: 'master', status: 404, code: 'not_found',
        message: 'Unknown Notifications route.', backHref: '#/notifications', backLabel: 'Open Notifications'
      };
    }
    if (rawQuery) {
      return {
        view: 'invalid_route', nav: 'master', status: 400, code: 'invalid_request',
        message: 'Notifications takes no query parameters.', backHref: '#/notifications', backLabel: 'Open Notifications'
      };
    }
    return { view: 'master_status', nav: 'master' };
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
  if (section === 'domains' && parts[1] === 'import') {
    // "import" can never be a monitored domain (not a .com name).
    if (parts.length !== 2 || rawQuery) {
      return {
        view: 'invalid_route', nav: 'domains', status: 404, code: 'not_found',
        message: 'Unknown Import domains route.', backHref: lastDomainsHash, backLabel: 'Back to Domains'
      };
    }
    return { view: 'domain_import', nav: 'domains' };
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

function gatewayNote(status) {
  if (status === 502) return 'Bad gateway (HTTP 502): the panel gateway received an invalid or oversized answer from the operator API.';
  if (status === 504) return 'Gateway timeout (HTTP 504): the operator API did not answer in time.';
  if (status === 503) return 'Unavailable (HTTP 503): Master state or operator API cannot be read safely. Never shown as an empty list or 404.';
  return null;
}

function renderShellError(title, status, error, backHref, backLabel) {
  screen.removeAttribute('aria-busy');
  const isRetryable = status === 502 || status === 503 || status === 504;
  const isAuth = status === 401 || status === 403;
  const cls = (isRetryable || isAuth) ? 'err' : 'warn';
  const note = gatewayNote(status)
    || (isAuth ? 'Sign in again or reload the panel. No automatic retries are sent.' : null);
  screen.replaceChildren(
    backHref ? el('p', {}, el('a', { class: 'link', href: backHref }, `← ${backLabel}`)) : null,
    el('h1', { id: 'page-title' }, title),
    el('div', { class: `banner ${cls}`, role: 'alert' },
      el('div', {},
        el('strong', {}, `HTTP ${status} · ${error.code}`),
        el('p', {}, error.message),
        note ? el('small', {}, note) : null
      ),
      isRetryable
        ? el('button', { type: 'button', dataset: { action: 'retry' } }, 'Retry')
        : (!isAuth ? el('a', { class: 'btn primary', href: backHref || '#/servers' }, backLabel || 'Return to Servers') : null)
    )
  );
  announce(`Error ${status}: ${error.message}`);
  focusHeading();
}

// ---------------------------------------------------------------------------
// Shell View 1: Servers & Agent Detail (servers.js) + Master Status (master-status.js)
// ---------------------------------------------------------------------------
const servers = createServersController({
  client, el, pill, fmtTime, relTime, announce, screen,
  getLastServersHash: () => lastServersHash,
  setLastServersHash: h => { lastServersHash = h; },
  renderShellError,
  onLoadMore: () => runRoute({ append: 'servers' }),
  pageSize: AGENTS_PAGE_SIZE,
  incidentsPageSize: INCIDENTS_PAGE_SIZE,
  joinMaxPages: AGENT_JOIN_MAX_PAGES
});

const masterStatus = createMasterStatusController({
  isFixtureMode: client.isFixtureMode,
  getScenario: () => client.getScenario(),
  el, pill, fmtTime, announce, screen, renderShellError
});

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
      el('div', { class: 'actions' },
        pill(inc.severity),
        pill(inc.condition),
        pill(inc.lifecycle),
        inc.silenced_until ? pill(`Server silenced until ${fmtTime(inc.silenced_until)}`, 'silenced') : null,
        inc.incident_silence ? pill(`Incident silenced until ${fmtTime(inc.incident_silence.until)}`, 'silenced') : null
      )
    ),
    inc.condition === 'active' && inc.lifecycle === 'closed'
      ? el('div', { class: 'banner warn', role: 'status' }, `Closed while active: ${inc.close_reason || 'Problem still active on server.'}`)
      : null,
    inc.incident_silence
      ? el('div', { class: 'banner info', role: 'status' },
          `Occurrence silenced (${inc.incident_silence.minutes} min) until ${fmtTime(inc.incident_silence.until)}: ${inc.incident_silence.reason}`)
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

const addServer = createAddServerController({
  el, screen, pill, announce, getLastServersHash: () => lastServersHash, fixture: client.isFixtureMode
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

const domainImport = createDomainImportController({
  importClient: createImportClient({ fixture: client.isFixtureMode }),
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
  currentView = route.view;
  const routeKey = ['domain_detail', 'domain_edit', 'domain_notifications'].includes(route.view)
    ? `${route.view}:${route.domain}` : route.view;
  const sameDomain = route.view === 'domain_detail' && routeKey === lastRouteKey;
  lastRouteKey = routeKey;
  updateNav(route.nav);

  try {
    if (route.view === 'invalid_route') {
      renderShellError('Invalid route', route.status, { code: route.code, message: route.message }, route.backHref, route.backLabel);
    } else if (route.view === 'servers') {
      const outcome = await servers.renderList(route.filter, { append: append === 'servers', signal });
      if (outcome && outcome.focusTarget === 'heading') focusHeading();
    } else if (route.view === 'add_server') {
      addServer.render(route.sessionId, signal);
      focusHeading();
    } else if (route.view === 'agent') {
      const outcome = await servers.renderDetail(route.id, route.changes, { signal });
      if (outcome && outcome.focusTarget === 'heading') focusHeading();
    } else if (route.view === 'master_status') {
      const outcome = await masterStatus.render(signal);
      if (outcome && outcome.focusTarget === 'heading') focusHeading();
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
    } else if (route.view === 'domain_import') {
      const outcome = domainImport.render(signal);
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
    screen.removeAttribute('aria-busy');
    renderShellError('Unexpected error', 503, { code: 'state_unavailable', message: 'Failed to render view.' });
  }
}

const navEl = document.querySelector('nav[aria-label="Master panel"]');
if (navEl && !navEl.querySelector('a[data-nav="master"]')) {
  navEl.append(el('a', { href: '#/notifications', dataset: { nav: 'master' } }, 'Notifications'));
}

const skipLink = document.querySelector('.skip-link');
const mainContent = document.getElementById('main-content');
if (skipLink && mainContent) {
  skipLink.addEventListener('click', ev => {
    ev.preventDefault();
    mainContent.focus();
  });
}

document.addEventListener('keydown', ev => {
  if (ev.key !== 'Escape' || ev.defaultPrevented) return;
  const tag = ev.target && ev.target.tagName;
  if (tag === 'INPUT' || tag === 'SELECT' || tag === 'TEXTAREA') return;
  if (currentView === 'agent') {
    window.location.hash = lastServersHash;
  } else if (currentView === 'incident') {
    window.location.hash = lastIncidentsHash;
  }
});

if (client.isFixtureMode) {
  fixtureControls.hidden = false;
  scenarioSelect.value = client.getScenario();
  modePill.textContent = 'Fixture preview · Read-only';
  modeDetail.textContent = 'Explicit ?fixture preview mode · Operator API v1';
  scenarioSelect.addEventListener('change', () => {
    client.setScenario(scenarioSelect.value);
    servers.resetPaginationMemory();
    domains.resetPaginationMemory();
    runRoute();
  });
}

window.addEventListener('hashchange', () => runRoute());
// The back-forward cache must not restore an enrollment token or stale delivery claims.
window.addEventListener('pagehide', () => {
  if (currentView === 'add_server' || currentView === 'master_status') {
    activeController?.abort();
    masterStatus.destroy();
  }
});
window.addEventListener('pageshow', event => {
  if (event.persisted && (currentView === 'add_server' || currentView === 'master_status')) runRoute();
});
document.getElementById('refresh-btn').addEventListener('click', () => runRoute());
document.addEventListener('click', ev => {
  if (ev.target.closest('button[data-action="retry"]')) runRoute();
});

if (!window.location.hash) window.history.replaceState(null, '', '#/servers');
runRoute();
