// Read-only Servers (Fleet) list and Agent detail views.
// Consumes existing Operator API v1 GET endpoints only:
//   GET /api/v1/operator/agents
//   GET /api/v1/operator/agents/{agent_id}?changes=N
//   GET /api/v1/operator/incidents?condition=active (bounded join)
// No writes, enrollment, removal, or token handling in this slice.

import { parseStrictQuery } from './operator-client.js';

const LIVENESS_OPTIONS = ['all', 'online', 'stale', 'offline', 'never_seen', 'unknown'];
const LIVENESS_LABELS = {
  all: 'All liveness states', online: 'Online', stale: 'Stale',
  offline: 'Offline', never_seen: 'Never seen', unknown: 'Unknown'
};
const CHANGES_OPTIONS = [10, 20, 50, 100];
const SERVERS_KEYS = new Set(['q', 'liveness']);
const AGENT_KEYS = new Set(['changes']);

export function buildServersHash(q, liveness) {
  const sp = new URLSearchParams();
  const trimmed = (q || '').trim();
  if (trimmed) sp.set('q', trimmed);
  if (liveness && liveness !== 'all') sp.set('liveness', liveness);
  const qs = sp.toString();
  return qs ? `#/servers?${qs}` : '#/servers';
}

export function parseServersQuery(rawQuery) {
  const parsed = parseStrictQuery(rawQuery, SERVERS_KEYS);
  if (!parsed.ok) return { ok: false, message: parsed.response.body.error.message };
  const liveness = parsed.params.liveness || 'all';
  if (!LIVENESS_OPTIONS.includes(liveness)) {
    return { ok: false, message: `Invalid liveness filter "${liveness}".` };
  }
  return { ok: true, q: parsed.params.q || '', liveness };
}

export function parseAgentDetailQuery(rawQuery) {
  const parsed = parseStrictQuery(rawQuery, AGENT_KEYS);
  if (!parsed.ok) return { ok: false, message: parsed.response.body.error.message };
  if (!Object.prototype.hasOwnProperty.call(parsed.params, 'changes')) return { ok: true, changes: 20 };
  const raw = parsed.params.changes;
  if (!/^[0-9]{1,3}$/.test(raw) || Number(raw) < 1 || Number(raw) > 100) {
    return { ok: false, message: 'changes must be a whole number from 1 to 100.' };
  }
  return { ok: true, changes: Number(raw) };
}

function fmtMap(obj, sep, joiner) {
  if (!obj || typeof obj !== 'object') return null;
  const entries = Object.entries(obj);
  return entries.length ? entries.map(([k, v]) => `${k}${sep}${v}`).join(joiner) : null;
}

function gatewayDetail(status) {
  if (status === 502) return 'Bad gateway (HTTP 502): invalid or oversized operator API answer.';
  if (status === 504) return 'Gateway timeout (HTTP 504): operator API did not answer in time.';
  if (status === 503) return 'Unavailable (HTTP 503): operator API or Master state unavailable.';
  return `Request failed (HTTP ${status}).`;
}

export function createServersController({
  client, el, pill, fmtTime, relTime, announce, screen,
  getLastServersHash, setLastServersHash, renderShellError,
  onLoadMore = null,
  pageSize = 4, incidentsPageSize = 3, joinMaxPages = 2
}) {
  let loadedAgents = [];
  let agentsNextCursor = null;
  let pageLoadErr = null;
  let searchQuery = '';
  let livenessFilter = 'all';

  function resetPaginationMemory() {
    loadedAgents = [];
    agentsNextCursor = null;
    pageLoadErr = null;
  }

  function renderLoading(title, detail) {
    screen.setAttribute('aria-busy', 'true');
    screen.replaceChildren(
      el('h1', { id: 'page-title' }, title),
      el('div', { class: 'banner info', role: 'status' },
        el('div', {}, el('strong', {}, 'Loading… '), detail)
      )
    );
  }

  function renderProblemsCell(problems, highestSeverity) {
    const list = Array.isArray(problems) ? problems : [];
    if (!list.length) {
      return el('div', { class: 'pill-row' }, pill(highestSeverity || 'OK'));
    }
    return el('div', { class: 'pill-row' },
      pill(highestSeverity || list[0].severity),
      ...list.slice(0, 3).map(p => pill(`${p.component} ${p.severity}`, p.severity)),
      list.length > 3 ? el('span', { class: 'muted' }, `+${list.length - 3} more`) : null
    );
  }

  function renderAgentRow(a) {
    const version = a.agent_version || 'unknown';
    const lastSeen = a.last_seen ? `${fmtTime(a.last_seen)} (${relTime(a.last_seen)})` : 'Never seen';
    const problemCount = Array.isArray(a.problems) ? a.problems.length : 0;
    return el('tr', { role: 'row' },
      el('td', { role: 'cell', 'data-label': 'Server' },
        el('a', { class: 'link', href: `#/servers/${encodeURIComponent(a.agent_id)}` }, a.hostname || a.agent_id),
        el('span', { class: 'subline mono' }, a.agent_id),
        el('span', { class: 'mobile-meta' },
          `v${version} · ${a.highest_severity || 'OK'}${problemCount ? ` · ${problemCount} problem${problemCount === 1 ? '' : 's'}` : ''}`
        )
      ),
      el('td', { role: 'cell', 'data-label': 'Liveness' }, pill(a.liveness)),
      el('td', { role: 'cell', 'data-label': 'Version', class: 'hide-mobile mono' }, version),
      el('td', { role: 'cell', 'data-label': 'Last seen', class: 'tabular' }, lastSeen),
      el('td', { role: 'cell', 'data-label': 'Problems & Severity', class: 'hide-mobile' },
        renderProblemsCell(a.problems, a.highest_severity))
    );
  }

  async function renderList(filterState, { append = false, signal } = {}) {
    searchQuery = filterState.q || '';
    livenessFilter = filterState.liveness || 'all';
    const canonicalHash = buildServersHash(searchQuery, livenessFilter);
    setLastServersHash(canonicalHash);

    if (!append) {
      pageLoadErr = null;
      renderLoading('Servers', 'Fetching enrolled Agents from GET /api/v1/operator/agents…');
    } else {
      screen.setAttribute('aria-busy', 'true');
    }

    const cursor = append ? agentsNextCursor : null;
    const res = await client.getAgents({ limit: pageSize, cursor, signal });
    if (res.status !== 200) {
      if (append && loadedAgents.length > 0) {
        const err = res.body && res.body.error
          ? res.body.error
          : { code: 'state_unavailable', message: 'Next page could not be loaded.' };
        pageLoadErr = { status: res.status, error: err };
        screen.removeAttribute('aria-busy');
      } else {
        renderShellError('Servers', res.status, res.body.error);
        return { focusTarget: null };
      }
    } else {
      pageLoadErr = null;
      const incoming = Array.isArray(res.body.agents) ? res.body.agents : [];
      if (append) {
        const seen = new Set(loadedAgents.map(a => a.agent_id));
        loadedAgents = loadedAgents.concat(incoming.filter(a => !seen.has(a.agent_id)));
      } else {
        loadedAgents = incoming;
      }
      agentsNextCursor = res.body.next_cursor || null;
      screen.removeAttribute('aria-busy');
    }

    const count = s => loadedAgents.filter(a => a.liveness === s).length;
    const staleCount = count('stale');
    const offlineCount = count('offline');
    const hasMore = agentsNextCursor !== null;
    const incomplete = hasMore || pageLoadErr !== null;

    const heading = el('div', { class: 'heading' },
      el('div', {},
        el('h1', { id: 'page-title' }, 'Servers'),
        el('p', { class: 'muted mono' }, 'GET /api/v1/operator/agents · Read-only fleet view')
      ),
      el('a', { class: 'btn', href: '#/servers/add' }, 'Add Server')
    );

    if (!loadedAgents.length) {
      const emptyCard = el('section', { class: 'card', role: 'status' },
        el('div', { class: 'pill-row', style: 'margin-bottom:8px' }, pill('200 OK · Empty', 'open')),
        el('h2', {}, 'No Agents enrolled yet'),
        el('p', { class: 'muted' }, 'This Master has no enrolled servers in the registry.')
      );
      screen.replaceChildren(heading, emptyCard);
      announce('Servers loaded: no Agents enrolled yet.');
      return { focusTarget: 'heading' };
    }

    const scopeNote = incomplete ? el('div', { class: 'banner info', role: 'note', id: 'servers-loaded-note' },
      el('div', {}, el('strong', {}, 'Partial results (loaded pages only). '),
        `Counts and filters cover only the ${loadedAgents.length} Agents loaded so far${pageLoadErr ? '; loading the next page failed' : '; more pages are available'}.`)) : null;

    const pageErrBanner = pageLoadErr ? el('div', { class: 'banner err', role: 'alert', id: 'servers-page-error' },
      el('div', {},
        el('strong', {}, `Next page failed: HTTP ${pageLoadErr.status} · ${pageLoadErr.error.code}`),
        el('p', {}, `${pageLoadErr.error.message} ${gatewayDetail(pageLoadErr.status)} Loaded rows below remain visible.`)),
      (pageLoadErr.status === 502 || pageLoadErr.status === 503 || pageLoadErr.status === 504)
        ? el('button', { type: 'button', id: 'retry-servers-page',
            onClick: () => (onLoadMore ? onLoadMore() : renderList({ q: searchQuery, liveness: livenessFilter }, { append: true })) },
            'Retry next page')
        : null) : null;

    const staleBanner = (staleCount > 0 || offlineCount > 0)
      ? el('div', { class: `banner ${offlineCount > 0 ? 'err' : 'warn'}`, role: 'status', id: 'servers-telemetry-banner' },
          el('div', {}, el('strong', {}, offlineCount > 0 ? 'Fleet attention needed: ' : 'Stale telemetry detected: '),
            `${offlineCount} offline, ${staleCount} stale among loaded Agents.`)) : null;

    const statLabel = incomplete ? ' (loaded)' : '';
    const stats = el('div', { class: 'stats', 'aria-label': incomplete ? 'Loaded fleet counts (partial)' : 'Fleet counts' },
      el('div', { class: 'card stat-card' }, el('span', { class: 'muted' }, `Online${statLabel}`), el('strong', { class: 'tabular' }, String(count('online')))),
      el('div', { class: 'card stat-card' }, el('span', { class: 'muted' }, `Stale${statLabel}`), el('strong', { class: 'tabular' }, String(staleCount))),
      el('div', { class: 'card stat-card' }, el('span', { class: 'muted' }, `Offline${statLabel}`), el('strong', { class: 'tabular' }, String(offlineCount))),
      el('div', { class: 'card stat-card' }, el('span', { class: 'muted' }, `Never seen / Unknown${statLabel}`), el('strong', { class: 'tabular' }, String(count('never_seen') + count('unknown'))))
    );

    const tbody = el('tbody', { role: 'rowgroup' });
    const tableWrap = el('div', { class: 'table-wrap' },
      el('table', { class: 'responsive-table', role: 'table' },
        el('thead', { role: 'rowgroup' },
          el('tr', { role: 'row' },
            el('th', { scope: 'col', role: 'columnheader' }, 'Server'),
            el('th', { scope: 'col', role: 'columnheader' }, 'Liveness'),
            el('th', { scope: 'col', role: 'columnheader', class: 'hide-mobile' }, 'Version'),
            el('th', { scope: 'col', role: 'columnheader' }, 'Last seen'),
            el('th', { scope: 'col', role: 'columnheader', class: 'hide-mobile' }, 'Problems & Severity')
          )
        ),
        tbody
      )
    );
    const emptyFilterNote = el('div', { class: 'empty-filter-box', role: 'status', hidden: true });
    const pagerSummary = el('span', { class: 'tabular' });

    function syncHash() {
      const next = buildServersHash(searchQuery, livenessFilter);
      setLastServersHash(next);
      if (window.location.hash !== next) {
        window.history.replaceState(null, '', next);
      }
    }

    function updateVisibleRows() {
      const q = searchQuery.trim().toLowerCase();
      const filtered = loadedAgents.filter(a => {
        const okQ = !q || `${a.hostname || ''} ${a.agent_id}`.toLowerCase().includes(q);
        const okL = livenessFilter === 'all' || a.liveness === livenessFilter;
        return okQ && okL;
      });
      tbody.replaceChildren(...filtered.map(renderAgentRow));
      tableWrap.hidden = filtered.length === 0;
      emptyFilterNote.hidden = filtered.length !== 0;
      if (filtered.length === 0) {
        emptyFilterNote.replaceChildren(
          el('p', { class: 'muted' }, incomplete
            ? `No matches among the ${loadedAgents.length} loaded Agents (list is incomplete — additional matching Agents may exist on unloaded pages).`
            : 'No servers match your filters.'
          ),
          el('button', {
            type: 'button',
            onClick: () => {
              searchQuery = '';
              livenessFilter = 'all';
              searchInput.value = '';
              livenessSelect.value = 'all';
              syncHash();
              updateVisibleRows();
              searchInput.focus();
            }
          }, 'Clear filters')
        );
      }
      pagerSummary.textContent =
        `Showing ${filtered.length} of ${loadedAgents.length} loaded Agents` +
        (pageLoadErr ? ' (next page failed · partial list)' : (hasMore ? ' (more pages available)' : ' (end of list)'));
    }

    const searchInput = el('input', {
      id: 'servers-search',
      type: 'search',
      value: searchQuery,
      'aria-label': 'Search loaded servers by hostname or Agent ID',
      placeholder: 'Search hostname or Agent ID…',
      onInput: ev => {
        searchQuery = ev.target.value;
        syncHash();
        updateVisibleRows();
      }
    });

    const livenessSelect = el('select', {
      id: 'servers-liveness',
      'aria-label': 'Filter loaded servers by liveness',
      onChange: ev => {
        livenessFilter = ev.target.value;
        syncHash();
        updateVisibleRows();
      }
    }, ...LIVENESS_OPTIONS.map(opt =>
      el('option', { value: opt, selected: livenessFilter === opt }, LIVENESS_LABELS[opt])
    ));

    const controls = el('div', { class: 'controls filter-bar' }, searchInput, livenessSelect);

    const loadMoreBtn = hasMore
      ? el('button', {
          type: 'button',
          class: 'primary',
          id: 'servers-load-more',
          onClick: () => (onLoadMore
            ? onLoadMore()
            : renderList({ q: searchQuery, liveness: livenessFilter }, { append: true }))
        }, 'Load next page (cursor)')
      : null;

    const pager = el('div', { class: 'footer-pager' }, pagerSummary, loadMoreBtn);
    updateVisibleRows();

    screen.replaceChildren(
      heading,
      scopeNote,
      pageErrBanner,
      staleBanner,
      stats,
      controls,
      el('div', { class: 'card', style: 'padding:0;overflow:hidden' }, tableWrap, emptyFilterNote, pager)
    );
    announce(pageLoadErr
      ? `Next page failed (HTTP ${pageLoadErr.status}); ${loadedAgents.length} loaded Agents kept.`
      : `Servers loaded: ${loadedAgents.length} Agents loaded${hasMore ? ', more pages available' : ''}.`);
    return { focusTarget: append ? null : 'heading' };
  }

  async function scanActiveIncidents(agentId, signal) {
    const matched = [];
    let joinErr = null;
    let cursor = null;
    let pagesRead = 0;
    let scannedCount = 0;

    for (let p = 0; p < joinMaxPages; p += 1) {
      const ir = await client.getIncidents({ condition: 'active', limit: incidentsPageSize, cursor, signal });
      if (ir.status !== 200) {
        joinErr = ir;
        break;
      }
      pagesRead += 1;
      const rows = Array.isArray(ir.body.incidents) ? ir.body.incidents : [];
      scannedCount += rows.length;
      for (const inc of rows) {
        if (inc.agent_id === agentId) matched.push(inc);
      }
      cursor = ir.body.next_cursor || null;
      if (!cursor) break;
    }

    return {
      matched,
      joinErr,
      partialJoin: joinErr === null && cursor !== null,
      pagesRead,
      scannedCount
    };
  }

  function renderIncidentsCardBody(agentId, joinState, cardNode, signal) {
    const children = [el('h2', {}, 'Active incidents on this server')];

    if (joinState.joinErr) {
      const err = joinState.joinErr.body && joinState.joinErr.body.error
        ? joinState.joinErr.body.error
        : { code: 'state_unavailable', message: 'Active incidents could not be read.' };
      children.push(
        el('div', { class: 'banner err', role: 'alert', id: 'agent-incidents-error' },
          el('div', {},
            el('strong', {}, `HTTP ${joinState.joinErr.status} · ${err.code}`),
            el('p', {}, `${err.message} ${gatewayDetail(joinState.joinErr.status)} Agent diagnostics above remain valid; this is not "0 incidents".`)
          ),
          el('button', {
            type: 'button',
            id: 'retry-agent-incidents',
            onClick: async () => {
              cardNode.setAttribute('aria-busy', 'true');
              let retried;
              try {
                retried = await scanActiveIncidents(agentId, signal);
              } catch (e) {
                if (e && e.name === 'AbortError') return;
                retried = {
                  matched: [], joinErr: { status: 503, body: { error: { code: 'state_unavailable', message: 'Active incidents could not be read.' } } },
                  partialJoin: false, pagesRead: 0, scannedCount: 0
                };
              }
              if (!cardNode.isConnected || (signal && signal.aborted)) return;
              cardNode.removeAttribute('aria-busy');
              renderIncidentsCardBody(agentId, retried, cardNode, signal);
              announce(retried.joinErr
                ? `Active incidents still unavailable (HTTP ${retried.joinErr.status}).`
                : `Active incidents reloaded: ${retried.matched.length} found.`);
            }
          }, 'Retry incidents')
        )
      );
      cardNode.replaceChildren(...children);
      return;
    }

    if (joinState.partialJoin) {
      children.push(
        el('div', { class: 'banner warn', role: 'status', id: 'agent-partial-join' },
          el('div', {},
            el('strong', {}, 'Partial incident list (bounded join cap reached). '),
            `Scanned ${joinState.pagesRead} pages (${joinState.scannedCount} active incidents) because GET /incidents has no server-side agent_id filter. `,
            el('a', { class: 'link', href: '#/incidents?condition=active' }, 'Browse all active incidents →')
          )
        )
      );
    }

    if (!joinState.matched.length) {
      children.push(el('p', { class: 'muted' },
        joinState.partialJoin
          ? 'No active incidents matched this Agent within the scanned page cap.'
          : 'No active incidents found for this Agent.'
      ));
    } else {
      children.push(
        el('ul', { class: 'issue-list' }, ...joinState.matched.map(inc =>
          el('li', {},
            el('a', { class: 'link', href: `#/incidents/${encodeURIComponent(inc.incident_id)}` }, inc.summary || inc.component),
            ' ',
            pill(inc.severity),
            ' ',
            pill(inc.condition),
            ' ',
            pill(inc.lifecycle),
            inc.incident_silence ? [' ', pill(`Silenced until ${fmtTime(inc.incident_silence.until)}`, 'silenced')] : null,
            inc.condition === 'active' && inc.lifecycle === 'closed'
              ? el('span', { class: 'subline' }, `Closed while active${inc.close_reason ? `: ${inc.close_reason}` : ''}`)
              : null
          )
        ))
      );
    }

    cardNode.replaceChildren(...children);
  }

  function renderComponentsCard(agent) {
    const components = Array.isArray(agent.components) ? agent.components : [];
    return el('section', { class: 'card', id: 'agent-components' },
      el('h2', {}, `Components (${components.length})`),
      components.length === 0
        ? el('p', { class: 'muted' }, 'No component diagnostics have been reported for this Agent yet.')
        : el('div', { class: 'table-wrap' },
            el('table', { class: 'responsive-table', role: 'table' },
              el('thead', { role: 'rowgroup' },
                el('tr', { role: 'row' },
                  el('th', { scope: 'col', role: 'columnheader' }, 'Component'),
                  el('th', { scope: 'col', role: 'columnheader' }, 'Status'),
                  el('th', { scope: 'col', role: 'columnheader' }, 'Observed (UTC)'),
                  el('th', { scope: 'col', role: 'columnheader' }, 'Delivery'),
                  el('th', { scope: 'col', role: 'columnheader' }, 'Metrics')
                )
              ),
              el('tbody', { role: 'rowgroup' },
                ...components.map(c => el('tr', { role: 'row' },
                  el('td', { role: 'cell', 'data-label': 'Component' }, el('strong', {}, c.component)),
                  el('td', { role: 'cell', 'data-label': 'Status' }, pill(c.status)),
                  el('td', { role: 'cell', 'data-label': 'Observed (UTC)', class: 'tabular' }, fmtTime(c.observed_at)),
                  el('td', { role: 'cell', 'data-label': 'Delivery' }, pill(c.delivery === 'delayed' ? 'Delayed' : 'Live', c.delivery === 'delayed' ? 'delayed' : 'live')),
                  el('td', { role: 'cell', 'data-label': 'Metrics', class: 'mono' }, fmtMap(c.metrics, '=', ', ') || '—')
                ))
              )
            )
          )
    );
  }

  function renderChangesCard(agent, changesLimit) {
    const recent = Array.isArray(agent.recent_changes) ? agent.recent_changes : [];
    const options = CHANGES_OPTIONS.includes(changesLimit) ? CHANGES_OPTIONS : [...CHANGES_OPTIONS, changesLimit].sort((a, b) => a - b);
    const changesSelect = el('select', {
      id: 'agent-changes-limit',
      'aria-label': 'Recent changes limit',
      onChange: ev => {
        const nextVal = Number(ev.target.value);
        const suffix = nextVal === 20 ? '' : `?changes=${nextVal}`;
        window.location.hash = `#/servers/${encodeURIComponent(agent.agent_id)}${suffix}`;
      }
    }, ...options.map(n => el('option', { value: String(n), selected: changesLimit === n }, `Last ${n} changes`)));

    return el('section', { class: 'card', id: 'agent-recent-changes' },
      el('div', { class: 'heading', style: 'margin-bottom:10px' },
        el('h2', { style: 'margin:0' }, `Recent changes (${recent.length})`),
        changesSelect
      ),
      recent.length === 0
        ? el('p', { class: 'muted' }, 'No recent status changes recorded for this Agent.')
        : el('ul', { class: 'timeline' }, ...recent.map(ch => {
            const itemText = fmtMap(ch.items, ': ', ' · ');
            return el('li', {},
              el('div', {},
                el('strong', {}, ch.component),
                ' ',
                pill(ch.previous_status || 'UNKNOWN'),
                ' → ',
                pill(ch.new_status || 'UNKNOWN'),
                ' ',
                pill(ch.delivery === 'delayed' ? 'Delayed' : 'Live', ch.delivery === 'delayed' ? 'delayed' : 'live'),
                itemText ? el('span', { class: 'subline mono' }, itemText) : null
              ),
              el('span', { class: 'mono tabular' },
                `Obs ${fmtTime(ch.observed_at)}${ch.recorded_at ? ` · Rec ${fmtTime(ch.recorded_at)}` : ''}`
              )
            );
          }))
    );
  }

  async function renderDetail(agentId, changesLimit, { signal } = {}) {
    renderLoading('Server detail', `Fetching Agent ${agentId}…`);
    const res = await client.getAgent(agentId, { changes: changesLimit, signal });
    if (res.status !== 200) {
      renderShellError('Server detail', res.status, res.body.error, getLastServersHash(), 'Back to Servers');
      return { focusTarget: null };
    }

    const agent = res.body.agent;
    const joinState = await scanActiveIncidents(agent.agent_id, signal);
    screen.removeAttribute('aria-busy');

    const livenessBanner = agent.liveness === 'online' ? null : el('div', {
      class: `banner ${agent.liveness === 'offline' ? 'err' : (agent.liveness === 'never_seen' ? 'info' : 'warn')}`,
      role: 'status', id: 'agent-liveness-banner'
    }, el('div', {},
      el('strong', {},
        agent.liveness === 'offline' ? 'Agent offline. ' :
        agent.liveness === 'stale' ? 'Telemetry is stale. ' :
        agent.liveness === 'never_seen' ? 'Awaiting first heartbeat. ' : 'Liveness unknown. '),
      agent.liveness === 'offline' ? 'No recent heartbeat received by the Master.' :
      agent.liveness === 'stale' ? 'Last reported diagnostics may be outdated.' :
      agent.liveness === 'never_seen' ? 'This Agent is enrolled in the registry but has not reported yet.' :
      'The Master registry reports an unrecognized liveness state.'));

    const hasDelayed = (Array.isArray(agent.components) && agent.components.some(c => c.delivery === 'delayed'))
      || (Array.isArray(agent.recent_changes) && agent.recent_changes.some(c => c.delivery === 'delayed'));
    const delayedBanner = hasDelayed ? el('div', { class: 'banner warn', role: 'status', id: 'agent-delayed-banner' },
      el('div', {}, el('strong', {}, 'Delayed telemetry present. '),
        'One or more components or recent changes were delivered after a Master outage and are marked Delayed below.')) : null;

    const problems = Array.isArray(agent.problems) ? agent.problems : [];
    const summaryCard = el('section', { class: 'card', id: 'agent-summary' },
      el('h2', {}, 'Agent identity & summary'),
      el('dl', { class: 'kv tabular' },
        el('div', {}, el('dt', {}, 'Agent version'), el('dd', { class: 'mono' }, agent.agent_version || 'unknown')),
        el('div', {}, el('dt', {}, 'Liveness'), el('dd', {}, pill(agent.liveness))),
        el('div', {}, el('dt', {}, 'Last seen'), el('dd', {}, agent.last_seen ? `${fmtTime(agent.last_seen)} (${relTime(agent.last_seen)})` : 'Never seen')),
        el('div', {}, el('dt', {}, 'Enrolled at'), el('dd', {}, fmtTime(agent.enrolled_at))),
        el('div', {}, el('dt', {}, 'Active problems'),
          el('dd', {}, problems.length
            ? el('div', { class: 'pill-row' }, ...problems.map(p => pill(`${p.component}: ${p.severity}`, p.severity)))
            : el('span', { class: 'muted' }, 'None')
          )
        )
      )
    );

    const incidentsCard = el('section', { class: 'card', id: 'agent-active-incidents' });
    renderIncidentsCardBody(agent.agent_id, joinState, incidentsCard, signal);

    const chartsPlaceholder = el('section', { class: 'card placeholder-card', id: 'agent-charts-placeholder' },
      el('h2', {}, 'Metric charts & historical trends'),
      el('p', { class: 'muted' }, 'Retained time-series charts require a later backend history contract. Current component metrics are shown above.')
    );

    screen.replaceChildren(
      el('p', {}, el('a', { class: 'link', href: getLastServersHash(), id: 'back-to-servers' }, '← Back to Servers'),
        el('span', { class: 'muted mono' }, ` · GET /api/v1/operator/agents/${agent.agent_id}?changes=${changesLimit}`)),
      el('div', { class: 'heading' },
        el('div', {}, el('h1', { id: 'page-title' }, agent.hostname || agent.agent_id), el('p', { class: 'muted mono' }, agent.agent_id)),
        el('div', { class: 'actions' }, pill(agent.liveness), pill(`Severity: ${agent.highest_severity || 'OK'}`, agent.highest_severity || 'ok'))),
      livenessBanner, delayedBanner,
      el('div', { class: 'stack' }, summaryCard, incidentsCard, renderComponentsCard(agent), renderChangesCard(agent, changesLimit), chartsPlaceholder)
    );

    announce(`Server detail loaded for ${agent.hostname || agent.agent_id}.`);
    return { focusTarget: 'heading' };
  }

  return { renderList, renderDetail, resetPaginationMemory };
}
