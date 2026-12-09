// Domains list & detail views.
// Observations come from the Operator API v1 client adapter (GET-only, opaque cursors).
// "Add domain" opens the wizard (domain-setup.js). When the authenticated panel can read
// the saved configuration (saveClient.state), configured domains that have no observation
// yet are listed as "Awaiting first observation" rows. That overlay comes from the saved
// configuration file, so it survives a reload; a row disappears once observations exist.

export function createDomainsController({ client, saveClient = null, el, pill, fmtTime, announce, screen, getLastDomainsHash, setLastDomainsHash, hasSetupDraft = () => false, hasEditDraft = () => false, hasNotifyDraft = () => false }) {
  // Maps `${limitStr}\0${opaqueCursor}` -> previous opaque cursor (null for page 1).
  // Populated only when stepping forward via server-returned next_cursor, so a cold
  // cursor link knows its previous cursor is unknown and offers "First page" instead.
  const prevCursorMap = new Map();
  const observedDomains = new Set();
  let domainSearchTerm = '';
  let pendingTabFocusId = null;
  let savedNotice = null;      // { domain, revision, kind, action } shown once after a save/edit

  // Called after saved/duplicate (create or edit); optionally filters the list to domain.
  function noteSaved({ domain, revision, kind, action = 'saved' }, { filterList = true } = {}) {
    savedNotice = { domain, revision, kind, action };
    if (filterList) domainSearchTerm = domain;
  }

  function renderSavedNotice(notice) {
    if (!notice) return null;
    if (notice.action === 'notifications') {
      const head = notice.kind === 'duplicate'
        ? `${notice.domain} notification preferences were already saved by this request (revision ${notice.revision}). `
        : `${notice.domain} notification preferences saved (revision ${notice.revision}). `;
      return el('section', { class: 'banner info', role: 'status' }, el('div', {},
        el('strong', {}, head), 'Saving sends no Telegram message and does not test delivery; open Notifications to check runtime adoption.'));
    }
    if (notice.action === 'updated') {
      const head = notice.kind === 'duplicate'
        ? `${notice.domain} schedules were already updated by this request (configuration revision ${notice.revision}). `
        : `${notice.domain} schedules updated (configuration revision ${notice.revision}). `;
      return el('section', { class: 'banner info', role: 'status' }, el('div', {},
        el('strong', {}, head), 'No crontab was changed and no notification was sent.'));
    }
    return el('section', { class: 'banner info', role: 'status' }, el('div', {},
      el('strong', {}, notice.kind === 'duplicate'
        ? `${notice.domain} was already saved by this request (configuration revision ${notice.revision}). `
        : `${notice.domain} saved (configuration revision ${notice.revision}). `),
      'It is listed as Awaiting first observation until a probe reports. No crontab was changed and no notification was sent.'));
  }

  function renderConfiguredRow(name, revision) {
    return el('tr', { role: 'row', class: 'configured-row' },
      el('td', { role: 'cell', 'data-label': 'Domain' },
        el('strong', {}, name),
        el('span', { class: 'subline' }, `Configured (revision ${revision}); no probe report yet`),
        el('span', { class: 'subline' },
          el('a', { class: 'link', href: `#/domains/${encodeURIComponent(name)}/edit` },
            hasEditDraft(name) ? 'Continue schedule edit' : 'Edit schedules'),
          ' · ',
          el('a', { class: 'link', href: `#/domains/${encodeURIComponent(name)}/notifications` },
            hasNotifyDraft(name) ? 'Continue notifications' : 'Notifications'))),
      el('td', { role: 'cell', 'data-label': 'Primary HTTPS & Freshness' },
        el('div', { class: 'pill-row' }, pill('Awaiting first observation', 'awaiting')),
        el('span', { class: 'subline' }, 'No HTTPS observation received yet')),
      el('td', { role: 'cell', 'data-label': 'Endpoint issues & Open incidents' }, el('span', { class: 'muted' }, 'None')),
      el('td', { role: 'cell', 'data-label': 'Last observation', class: 'tabular' }, el('span', { class: 'muted' }, 'Awaiting first observation'))
    );
  }

  function fmtConfigRev(rev) {
    return rev === null || rev === undefined ? 'rev unknown' : `rev ${rev}`;
  }

  function buildDomainsHash(limitStr, opaqueCursor = null) {
    const parts = [`limit=${encodeURIComponent(limitStr)}`];
    if (opaqueCursor !== null && opaqueCursor !== undefined) {
      parts.push(`cursor=${encodeURIComponent(opaqueCursor)}`);
    }
    return `#/domains?${parts.join('&')}`;
  }

  function primaryPill(primary) {
    if (!primary) return pill('Awaiting first observation', 'awaiting');
    return pill(primary.status, primary.status.toLowerCase());
  }

  function freshnessPill(freshness) {
    const label = freshness ? freshness[0].toUpperCase() + freshness.slice(1) : 'Unknown';
    return pill(label, (freshness || 'unknown').toLowerCase());
  }

  function outcomePill(outcome) {
    return pill(outcome || 'UNKNOWN', (outcome || 'unknown').toLowerCase());
  }

  function severityPill(sev) {
    return pill(sev || 'OK', (sev || 'ok').toLowerCase());
  }

  function resetPaginationMemory() {
    prevCursorMap.clear();
  }

  function renderDomainError(title, breadcrumbText, status, error, isDetail = false) {
    const is503 = status === 503;
    const is404 = status === 404;
    const actions = el('div', { class: 'actions' },
      isDetail || !is503 ? el('a', { class: 'btn primary', href: getLastDomainsHash() }, 'Return to Domains') : null,
      is503 ? el('button', { type: 'button', class: 'btn primary', dataset: { action: 'retry' } }, 'Retry domain read') : null,
      !isDetail && !is503 ? el('a', { class: 'btn', href: '#/domains?limit=3' }, 'First page') : null,
      el('a', { class: 'btn', href: '#/servers' }, 'Open Servers'),
      el('a', { class: 'btn', href: '#/incidents' }, 'Open Incidents')
    );

    const box = el('section', { class: `banner ${is503 ? 'err' : 'warn'}`, role: 'alert' },
      el('div', {},
        el('div', { class: 'pill-row', style: 'margin-bottom:6px' }, pill(`HTTP ${status} · ${error.code}`, is503 ? 'critical' : 'warning')),
        el('strong', {}, is503 ? 'Domain monitoring state is unavailable' : (is404 ? 'Domain not found' : 'Invalid domain request')),
        el('p', {}, error.message),
        el('p', { class: 'muted' },
          is503
            ? 'This is a Master domain backend error (503), not an empty list or stale probe. Servers and Incidents remain usable.'
            : 'Check the domain name or query parameters, or return to the Domains list.'
        ),
        actions
      )
    );

    screen.removeAttribute('aria-busy');
    screen.replaceChildren(
      el('p', { class: 'muted mono' }, breadcrumbText),
      el('h1', { id: 'page-title' }, title),
      box
    );
    announce(`Domains error ${status}: ${error.code}`);
  }

  function renderDomainRow(row) {
    const primaryCell = el('td', { role: 'cell', 'data-label': 'Primary HTTPS & Freshness' },
      el('div', { class: 'pill-row' }, primaryPill(row.primary), freshnessPill(row.freshness)),
      el('span', { class: 'subline' },
        row.primary
          ? row.primary.reason + (row.primary.consecutive_failed > 0 ? ` (${row.primary.consecutive_failed} failed slots)` : '')
          : 'No HTTPS observation received yet'
      )
    );

    const issuesCell = el('td', { role: 'cell', 'data-label': 'Endpoint issues & Open incidents' });
    if (row.open_incidents.length === 0 && row.endpoint_issues.length === 0) {
      issuesCell.append(el('span', { class: 'muted' }, 'None'));
    } else {
      if (row.open_incidents.length > 0) {
        issuesCell.append(el('div', { class: 'pill-row' },
          ...row.open_incidents.map(inc => pill(`${inc.check} ${inc.severity}`, inc.severity.toLowerCase()))
        ));
      }
      if (row.endpoint_issues.length > 0) {
        const first = row.endpoint_issues[0];
        const extra = row.endpoint_issues.length > 1 ? ` (+${row.endpoint_issues.length - 1} more)` : '';
        issuesCell.append(el('span', { class: 'subline' },
          `${first.check} · ${first.endpoint}: ${first.outcome} — ${first.reason}${extra}`
        ));
      }
    }

    const obsCell = el('td', { role: 'cell', 'data-label': 'Last observation', class: 'tabular' },
      row.last_observation
        ? el('div', {},
            el('span', {}, fmtTime(row.last_observation.slot)),
            el('span', { class: 'subline' }, `Probe: ${row.last_observation.probe_label} · Received ${fmtTime(row.last_observation.received_at)}`)
          )
        : el('span', { class: 'muted' }, 'Awaiting first observation')
    );

    return el('tr', { role: 'row' },
      el('td', { role: 'cell', 'data-label': 'Domain' },
        el('a', { class: 'link', href: `#/domains/${encodeURIComponent(row.domain)}` }, row.domain),
        row.freshness === 'stale' ? el('span', { class: 'subline' }, 'Probe missed 3 slots + 2 min grace') : null
      ),
      primaryCell,
      issuesCell,
      obsCell
    );
  }

  async function renderList(rawQuery, signal) {
    const queryDisplay = `GET /api/v1/operator/domains${rawQuery ? `?${rawQuery}` : ''}`;
    const [res, configured] = await Promise.all([
      client.getDomains({ rawQuery, signal }),
      saveClient ? saveClient.state(signal) : Promise.resolve(null)
    ]);
    if (res.status !== 200) {
      renderDomainError('Domains', queryDisplay, res.status, res.body.error, false);
      return { focusTarget: 'heading' };
    }
    const notice = savedNotice;
    savedNotice = null;

    const sp = new URLSearchParams(rawQuery);
    const limitStr = sp.has('limit') ? sp.get('limit') : (client.isFixtureMode ? '3' : '100');
    const currentCursor = sp.has('cursor') ? sp.get('cursor') : null;
    setLastDomainsHash(buildDomainsHash(limitStr, currentCursor));

    const pageDomains = res.body.domains;
    const nextCursor = res.body.next_cursor;
    if (nextCursor) {
      prevCursorMap.set(`${limitStr}\0${nextCursor}`, currentCursor);
    }

    const cursorKey = currentCursor !== null ? `${limitStr}\0${currentCursor}` : null;
    const hasKnownPrev = cursorKey !== null && prevCursorMap.has(cursorKey);
    const prevCursor = hasKnownPrev ? prevCursorMap.get(cursorKey) : null;
    const isColdCursor = currentCursor !== null && !hasKnownPrev;

    // Configured domains with no observation on this page. Only a complete list (first
    // page, no next page) proves a domain has no observation at all; on a paged list it
    // may be on another page, so it is counted instead of shown.
    const observed = new Set(pageDomains.map(d => d.domain));
    for (const name of observed) observedDomains.add(name);
    const config = configured && configured.kind === 'state' && configured.saving ? configured : null;
    const unobserved = config ? config.domains.filter(name => !observed.has(name)) : [];
    const completeList = currentCursor === null && !nextCursor;
    const overlay = completeList ? unobserved : [];
    const configNote = (() => {
      if (!completeList && unobserved.length) {
        return el('p', { class: 'muted', role: 'note' },
          `${unobserved.length} configured domain${unobserved.length === 1 ? ' is' : 's are'} not on this page. Domains awaiting their first observation are listed when the whole list fits on one page. `,
          el('a', { class: 'link', href: buildDomainsHash('100', null) }, 'Show 100 per page'));
      }
      if (configured && configured.kind !== 'state' && configured.status !== 404 && configured.code !== 'fixture') {
        return el('p', { class: 'muted', role: 'note' }, configured.kind === 'network'
          ? 'The saved domain configuration could not be read; only observed domains are shown.'
          : `The saved domain configuration could not be read (HTTP ${configured.status} · ${configured.code}); only observed domains are shown.`);
      }
      return null;
    })();
    const noticeBanner = renderSavedNotice(notice);

    const heading = el('div', { class: 'heading' },
      el('div', {},
        el('p', { class: 'muted mono' }, queryDisplay),
        el('h1', { id: 'page-title' }, 'Domains')
      ),
      el('div', { class: 'actions' },
        el('p', { class: 'muted' }, 'Freshness shown separately from Primary HTTPS'),
        el('a', { class: 'btn', href: '#/domains/import' }, 'Import from inventory'),
        el('a', { class: 'btn primary', href: '#/domains/setup' }, hasSetupDraft() ? 'Continue domain draft' : 'Add domain')
      )
    );

    screen.removeAttribute('aria-busy');

    if (pageDomains.length === 0 && overlay.length === 0) {
      const emptyBox = el('section', { class: 'card', role: 'status' },
        el('div', { class: 'pill-row', style: 'margin-bottom:8px' }, pill('200 OK · Empty', 'open')),
        el('h2', {}, 'No domains monitored yet'),
        el('p', { class: 'muted' }, 'No domain probe observations have been published to this Master yet.'),
        currentCursor !== null ? el('a', { class: 'btn primary', href: buildDomainsHash(limitStr, null) }, 'First page') : null
      );
      screen.replaceChildren(heading, noticeBanner || '', emptyBox, configNote || '');
      announce('No domains monitored yet.');
      return { focusTarget: 'heading' };
    }

    const tbody = el('tbody', { role: 'rowgroup' });
    const tableWrap = el('div', { class: 'table-wrap' },
      el('table', { class: 'responsive-table', role: 'table' },
        el('thead', { role: 'rowgroup' },
          el('tr', { role: 'row' },
            el('th', { scope: 'col', role: 'columnheader' }, 'Domain'),
            el('th', { scope: 'col', role: 'columnheader' }, 'Primary HTTPS & Freshness'),
            el('th', { scope: 'col', role: 'columnheader' }, 'Endpoint issues & Open incidents'),
            el('th', { scope: 'col', role: 'columnheader' }, 'Last observation')
          )
        ),
        tbody
      )
    );
    const emptyFilterNote = el('p', { class: 'muted', role: 'status', style: 'padding:14px', hidden: true }, 'No domains on this page match your filter.');
    const pagerSummary = el('span', { class: 'tabular' });

    function updateVisibleRows() {
      const q = domainSearchTerm.trim().toLowerCase();
      const visible = q ? pageDomains.filter(d => d.domain.includes(q)) : pageDomains;
      const visibleConfigured = q ? overlay.filter(name => name.includes(q)) : overlay;
      tbody.replaceChildren(...visible.map(renderDomainRow),
        ...visibleConfigured.map(name => renderConfiguredRow(name, config.revision)));
      const shown = visible.length + visibleConfigured.length;
      tableWrap.hidden = shown === 0;
      emptyFilterNote.hidden = shown !== 0;
      pagerSummary.textContent =
        `Showing ${shown} of ${pageDomains.length + overlay.length} on this page` +
        (overlay.length ? ` (${overlay.length} awaiting first observation)` : '') +
        (nextCursor ? ' · More pages available' : ' · End of list');
    }

    const searchInput = el('input', {
      id: 'domain-search',
      type: 'search',
      value: domainSearchTerm,
      'aria-label': 'Filter visible domains page by name',
      placeholder: 'Filter visible page…',
      onInput: ev => {
        domainSearchTerm = ev.target.value;
        updateVisibleRows();
      }
    });

    const limitOptions = ['2', '3', '5', '10', '100'];
    if (!limitOptions.includes(limitStr)) limitOptions.push(limitStr);
    const limitSelect = el('select', {
      id: 'domain-limit',
      'aria-label': 'Domains per page',
      onChange: ev => {
        prevCursorMap.clear();
        window.location.hash = buildDomainsHash(ev.target.value, null);
      }
    }, ...limitOptions.map(n => el('option', { value: n, selected: limitStr === n }, `${n} per page`)));

    const controls = el('div', { class: 'controls' }, searchInput, limitSelect);

    const pagerActions = el('div', { class: 'actions' },
      isColdCursor ? el('a', { class: 'btn', href: buildDomainsHash(limitStr, null) }, 'First page') : null,
      hasKnownPrev ? el('a', { class: 'btn', href: buildDomainsHash(limitStr, prevCursor) }, '← Previous page') : null,
      nextCursor
        ? el('a', { class: 'btn primary', href: buildDomainsHash(limitStr, nextCursor) }, 'Next page →')
        : el('button', { type: 'button', class: 'btn', disabled: true }, 'Next page →')
    );

    const pager = el('nav', { class: 'footer-pager', 'aria-label': 'Domains pagination' }, pagerSummary, pagerActions);

    updateVisibleRows();

    const container = el('div', { class: 'card', style: 'padding:0;overflow:hidden' }, tableWrap, emptyFilterNote, pager);
    screen.replaceChildren(heading, noticeBanner || '', controls, container, configNote || '');
    announce(notice
      ? `${notice.domain} saved. Domains list loaded, filtered to it.`
      : `Domains list loaded with ${pageDomains.length + overlay.length} rows.`);
    return { focusTarget: 'heading' };
  }

  function renderCertExpiryCard(d) {
    const exp = d.expiry.certificate;
    if (exp) {
      return el('div', { class: 'card stat-card' },
        el('span', { class: 'muted' }, 'Apex certificate expiry'),
        el('strong', { class: 'tabular' }, `${exp.days_remaining} days left`),
        el('div', { class: 'pill-row', style: 'margin-top:6px' }, outcomePill(exp.outcome)),
        el('span', { class: 'subline tabular' }, `Expires ${fmtTime(exp.expires_at)}`),
        el('span', { class: 'subline tabular' }, `Checked ${fmtTime(exp.checked_at)}`)
      );
    }
    const tlsCheck = d.checks.find(c => c.check === 'tls');
    const apexTls = tlsCheck ? tlsCheck.observations.find(o => o.endpoint === d.primary_endpoint) : null;
    if (apexTls) {
      const errText = (apexTls.evidence && apexTls.evidence.error) ? apexTls.evidence.error : apexTls.reason;
      return el('div', { class: 'card stat-card' },
        el('span', { class: 'muted' }, 'Apex certificate expiry'),
        el('strong', {}, 'No usable expiry'),
        el('div', { class: 'pill-row', style: 'margin-top:6px' }, outcomePill(apexTls.outcome)),
        el('span', { class: 'subline' }, errText),
        el('span', { class: 'subline tabular' }, `Checked ${fmtTime(apexTls.observed_at)}`)
      );
    }
    return el('div', { class: 'card stat-card' },
      el('span', { class: 'muted' }, 'Apex certificate expiry'),
      el('strong', {}, 'Awaiting'),
      el('span', { class: 'subline' }, 'TLS check has not run yet.')
    );
  }

  function renderRegExpiryCard(d) {
    const exp = d.expiry.registration;
    if (!exp) {
      return el('div', { class: 'card stat-card' },
        el('span', { class: 'muted' }, 'Domain registration expiry'),
        el('strong', {}, 'Awaiting'),
        el('span', { class: 'subline' }, 'Registration check has not run yet.')
      );
    }
    const hasDays = exp.days_remaining !== null && exp.days_remaining !== undefined;
    return el('div', { class: 'card stat-card' },
      el('span', { class: 'muted' }, 'Domain registration expiry'),
      el('strong', { class: 'tabular' }, hasDays ? `${exp.days_remaining} days left` : 'No usable expiry'),
      el('div', { class: 'pill-row', style: 'margin-top:6px' }, outcomePill(exp.outcome)),
      el('span', { class: 'subline tabular' }, exp.expires_at ? `Expires ${fmtTime(exp.expires_at)}` : (exp.error || 'Expiry unavailable')),
      el('span', { class: 'subline tabular' }, `Checked ${fmtTime(exp.checked_at)}`)
    );
  }

  function renderIncidentCard(inc) {
    const isActive = inc.condition === 'active';
    const cls = `incident-card${isActive ? ' active' : ''}${isActive && inc.severity === 'WARNING' ? ' warning' : ''}`;
    return el('article', { class: cls },
      el('div', { class: 'heading' },
        el('div', {},
          el('div', { class: 'pill-row', style: 'margin-bottom:6px' },
            severityPill(inc.severity),
            pill(inc.condition.toUpperCase(), isActive ? 'active' : 'recovered'),
            pill(inc.check, 'open')
          ),
          el('h3', {}, inc.summary)
        ),
        el('span', { class: 'mono muted' }, inc.incident_id)
      ),
      el('dl', { class: 'kv tabular' },
        el('div', {}, el('dt', {}, 'Since slot'), el('dd', {}, fmtTime(inc.since_slot))),
        el('div', {}, el('dt', {}, 'Opened at'), el('dd', {}, fmtTime(inc.opened_at))),
        el('div', {}, el('dt', {}, 'Recovered'), el('dd', {}, inc.recovered_at ? fmtTime(inc.recovered_at) : 'Active')),
        el('div', {}, el('dt', {}, 'Probe'), el('dd', {}, `${inc.probe_label} (${inc.probe_id})`)),
        inc.days_remaining !== null ? el('div', {}, el('dt', {}, 'Expiry'), el('dd', {}, `${inc.days_remaining} days (${fmtTime(inc.expires_at)})`)) : null
      ),
      el('div', { style: 'margin-top:10px' },
        el('strong', { style: 'font-size:13px' }, 'Evidence'),
        inc.evidence && inc.evidence.length
          ? el('ul', { class: 'issue-list tabular' }, ...inc.evidence.map(e => el('li', {}, `${fmtTime(e.slot)} — ${e.reason}`)))
          : el('p', { class: 'muted' }, 'No evidence slots recorded.')
      ),
      el('div', { style: 'margin-top:10px' },
        el('strong', { style: 'font-size:13px' }, 'Timeline'),
        el('ul', { class: 'timeline' },
          ...inc.timeline.map(ev => el('li', {},
            el('div', {}, el('strong', {}, ev.event.replace('_', ' ')), el('div', { class: 'muted' }, ev.detail)),
            el('span', { class: 'mono tabular' }, `slot ${fmtTime(ev.slot)}`)
          ))
        )
      )
    );
  }

  function buildOverviewPanel(d, isActive) {
    const panel = el('section', { role: 'tabpanel', id: 'panel-overview', 'aria-labelledby': 'tab-overview', hidden: !isActive });
    const hasPartial = d.checks.length > 0 || d.endpoint_issues.length > 0;

    if (d.freshness === 'awaiting' && !hasPartial) {
      panel.append(el('div', { class: 'card', role: 'status' },
        el('h2', {}, 'Waiting for first probe report'),
        el('p', { class: 'muted' }, 'This domain has no recorded check observations yet.')
      ));
      return panel;
    }

    if (d.freshness === 'awaiting' && hasPartial) {
      panel.append(el('div', { class: 'banner info', role: 'status' },
        el('div', {}, el('strong', {}, 'Primary HTTPS is awaiting first observation. '), 'Available DNS, TLS, or registration evidence is shown below.')
      ));
    }

    if (d.freshness === 'stale') {
      const staleSlot = d.primary && d.primary.slot ? d.primary.slot : (d.last_observation ? d.last_observation.slot : null);
      panel.append(el('div', { class: 'banner warn', role: 'status' },
        el('div', {},
          el('strong', {}, 'Probe reporting is stale. '),
          `Primary HTTPS (${d.primary ? d.primary.status : 'unknown'}) reflects primary slot ${fmtTime(staleSlot)} and has not been refreshed within the freshness window.`
        )
      ));
    }

    if (d.incidents.open.length > 0) {
      panel.append(el('div', { class: 'banner err' },
        el('div', {},
          el('strong', {}, `${d.incidents.open.length} open domain incident${d.incidents.open.length === 1 ? '' : 's'}: `),
          d.incidents.open.map(i => `${i.check} (${i.severity})`).join(' · ')
        ),
        el('a', { class: 'link', href: `#/domains/${encodeURIComponent(d.domain)}/incidents` }, 'Inspect timeline →')
      ));
    }

    const issuesCard = el('div', { class: 'card', style: 'margin-bottom:14px' },
      el('h2', {}, `Endpoint issues (${d.endpoint_issues.length})`),
      d.endpoint_issues.length === 0
        ? el('p', { class: 'muted' }, 'No non-PASS/OBSERVED endpoint issues reported outside primary HTTPS.')
        : el('ul', { class: 'issue-list' }, ...d.endpoint_issues.map(iss =>
            el('li', {}, outcomePill(iss.outcome), ' ', el('strong', {}, `${iss.check} · ${iss.endpoint}`), iss.target ? ` (${iss.target})` : '', `: ${iss.reason}`)
          ))
    );

    const checksCard = el('div', { class: 'card' },
      el('h2', {}, 'Latest checks'),
      d.checks.length === 0
        ? el('p', { class: 'muted' }, 'No checks recorded yet.')
        : el('div', { class: 'table-wrap' },
            el('table', { class: 'responsive-table', role: 'table' },
              el('thead', { role: 'rowgroup' },
                el('tr', { role: 'row' },
                  el('th', { scope: 'col', role: 'columnheader' }, 'Check'),
                  el('th', { scope: 'col', role: 'columnheader' }, 'Freshness'),
                  el('th', { scope: 'col', role: 'columnheader' }, 'Slot'),
                  el('th', { scope: 'col', role: 'columnheader' }, 'Next due'),
                  el('th', { scope: 'col', role: 'columnheader' }, 'Outcomes')
                )
              ),
              el('tbody', { role: 'rowgroup' },
                ...d.checks.map(c => el('tr', { role: 'row' },
                  el('td', { role: 'cell', 'data-label': 'Check' }, el('strong', {}, c.check), el('span', { class: 'subline' }, `${fmtConfigRev(c.config_revision)} · ${c.probe_label}`)),
                  el('td', { role: 'cell', 'data-label': 'Freshness' }, freshnessPill(c.freshness)),
                  el('td', { role: 'cell', 'data-label': 'Slot', class: 'tabular' }, fmtTime(c.slot)),
                  el('td', { role: 'cell', 'data-label': 'Next due', class: 'tabular' }, fmtTime(c.next_due)),
                  el('td', { role: 'cell', 'data-label': 'Outcomes' }, el('div', { class: 'pill-row' }, ...c.observations.map(o => outcomePill(`${o.endpoint}: ${o.outcome}`))))
                ))
              )
            )
          )
    );

    panel.append(issuesCard, checksCard);
    return panel;
  }

  function buildChecksPanel(d, isActive) {
    const panel = el('section', { role: 'tabpanel', id: 'panel-checks', 'aria-labelledby': 'tab-checks', hidden: !isActive });
    if (d.checks.length === 0) {
      panel.append(el('div', { class: 'card', role: 'status' }, el('h2', {}, 'No check observations yet'), el('p', { class: 'muted' }, 'Awaiting first probe run.')));
      return panel;
    }
    for (const c of d.checks) {
      const body = el('div', { class: 'check-body' },
        el('dl', { class: 'kv tabular' },
          el('div', {}, el('dt', {}, 'Slot'), el('dd', {}, fmtTime(c.slot))),
          el('div', {}, el('dt', {}, 'Received'), el('dd', {}, fmtTime(c.received_at))),
          el('div', {}, el('dt', {}, 'Next due'), el('dd', {}, fmtTime(c.next_due))),
          el('div', {}, el('dt', {}, 'Probe & config'), el('dd', {}, `${c.probe_label} · ${fmtConfigRev(c.config_revision)}`))
        ),
        ...c.observations.map(obs => {
          const evText = Object.entries(obs.evidence || {})
            .map(([k, v]) => `${k}: ${typeof v === 'object' && v !== null ? JSON.stringify(v) : String(v)}`).join(' · ');
          return el('div', { class: 'obs-card' },
            el('div', { class: 'heading' },
              el('div', {}, el('strong', {}, obs.endpoint), obs.target ? el('span', { class: 'muted mono' }, ` → ${obs.target}`) : null),
              outcomePill(obs.outcome)
            ),
            el('p', {}, obs.reason),
            el('span', { class: 'subline tabular' }, `Observed ${fmtTime(obs.observed_at)}`),
            evText ? el('span', { class: 'subline mono' }, evText) : null
          );
        })
      );
      panel.append(el('details', {
        class: 'check-item',
        open: c.observations.some(o => !['PASS', 'OBSERVED'].includes(o.outcome)) || c.freshness === 'stale'
      },
        el('summary', {},
          el('span', {}, `${c.check} (${c.observations.length})`),
          el('span', { class: 'pill-row' }, freshnessPill(c.freshness), ...c.observations.map(o => outcomePill(o.outcome)))
        ),
        body
      ));
    }
    return panel;
  }

  function buildIncidentsPanel(d, isActive) {
    const panel = el('section', { role: 'tabpanel', id: 'panel-incidents', 'aria-labelledby': 'tab-incidents', hidden: !isActive });
    panel.append(
      el('div', { class: 'card', style: 'margin-bottom:14px' },
        el('h2', {}, `Open domain incidents (${d.incidents.open.length})`),
        d.incidents.open.length === 0 ? el('p', { class: 'muted' }, 'No open incidents for this domain.') : d.incidents.open.map(renderIncidentCard)
      ),
      el('div', { class: 'card', style: 'margin-bottom:10px' },
        el('h2', {}, `Recent recovered incidents (${d.incidents.recent.length}, newest 10)`),
        d.incidents.recent.length === 0 ? el('p', { class: 'muted' }, 'No recent recovered incidents.') : d.incidents.recent.map(renderIncidentCard)
      ),
      el('p', { class: 'muted' }, 'Domain incidents are read-only and excluded from generic GET /api/v1/operator/incidents.')
    );
    return panel;
  }

  async function renderDetail(domainName, activeTab, rawQuery, sameDomain, signal) {
    const queryDisplay = `GET /api/v1/operator/domains/${domainName}${rawQuery ? `?${rawQuery}` : ''}`;
    const [res, configured] = await Promise.all([
      client.getDomain(domainName, { rawQuery, signal }),
      saveClient ? saveClient.state(signal) : Promise.resolve(null)
    ]);
    if (res.status !== 200) {
      renderDomainError(domainName, queryDisplay, res.status, res.body.error, true);
      return { focusTarget: 'heading' };
    }

    const d = res.body.domain;
    observedDomains.add(d.domain);
    const notice = savedNotice && savedNotice.domain === d.domain ? savedNotice : null;
    if (notice) savedNotice = null;
    const canEdit = Boolean(configured && configured.kind === 'state' && configured.saving && configured.domains.includes(d.domain));
    const breadcrumb = el('p', {},
      el('a', { class: 'link', href: getLastDomainsHash() }, '← Back to Domains'),
      el('span', { class: 'muted mono' }, ` · ${queryDisplay}`)
    );
    const heading = el('div', { class: 'heading' },
      el('div', {},
        el('h1', { id: 'page-title' }, d.domain),
        el('p', { class: 'muted' }, `Primary: ${d.primary_endpoint} · Endpoints: ${d.endpoints.join(', ')}`)
      ),
      el('div', { class: 'actions' },
        el('p', { class: 'muted tabular' }, d.last_observation ? `Probe: ${d.last_observation.probe_label} · Last obs ${fmtTime(d.last_observation.slot)}` : 'Awaiting first observation'),
        canEdit ? el('a', { class: 'btn primary', href: `#/domains/${encodeURIComponent(d.domain)}/edit` },
          hasEditDraft(d.domain) ? 'Continue schedule edit' : 'Edit schedules') : null,
        canEdit ? el('a', { class: 'btn', href: `#/domains/${encodeURIComponent(d.domain)}/notifications` },
          hasNotifyDraft(d.domain) ? 'Continue notifications' : 'Notifications') : null
      )
    );

    const summaryGrid = el('section', { class: 'stats', 'aria-label': 'Domain summary' },
      el('div', { class: 'card stat-card' },
        el('span', { class: 'muted' }, 'Primary HTTPS'),
        el('div', { class: 'pill-row', style: 'margin-top:6px' }, primaryPill(d.primary)),
        el('span', { class: 'subline' }, d.primary ? d.primary.reason : 'No HTTPS observation yet.'),
        d.primary ? el('span', { class: 'subline tabular' }, `Primary slot: ${fmtTime(d.primary.slot)} · Failed: ${d.primary.consecutive_failed}`) : null
      ),
      el('div', { class: 'card stat-card' },
        el('span', { class: 'muted' }, 'Probe freshness'),
        el('div', { class: 'pill-row', style: 'margin-top:6px' }, freshnessPill(d.freshness)),
        el('span', { class: 'subline' },
          d.freshness === 'stale' ? 'Missed 3 scheduled slots + 2 min grace.' :
          d.freshness === 'awaiting' ? 'Waiting for first HTTPS observation.' :
          d.freshness === 'unknown' ? 'No next_slots metadata from probe.' : 'Within freshness window.'
        )
      ),
      renderCertExpiryCard(d),
      renderRegExpiryCard(d)
    );

    const tabDefs = [
      { id: 'overview', label: 'Overview' },
      { id: 'checks', label: `Checks (${d.checks.length})` },
      { id: 'incidents', label: `Incidents (${d.incidents.open.length} open · ${d.incidents.recent.length} recent)` }
    ];
    const tablist = el('div', { class: 'tabs', role: 'tablist', 'aria-label': 'Domain detail sections' });
    tabDefs.forEach((t, idx) => {
      const selected = t.id === activeTab;
      tablist.append(el('button', {
        type: 'button',
        role: 'tab',
        id: `tab-${t.id}`,
        'aria-selected': String(selected),
        'aria-controls': `panel-${t.id}`,
        tabindex: selected ? '0' : '-1',
        onClick: () => {
          pendingTabFocusId = `tab-${t.id}`;
          window.location.hash = `#/domains/${encodeURIComponent(d.domain)}/${t.id}`;
        },
        onKeydown: ev => {
          let nextIdx = null;
          if (ev.key === 'ArrowRight') nextIdx = (idx + 1) % tabDefs.length;
          else if (ev.key === 'ArrowLeft') nextIdx = (idx - 1 + tabDefs.length) % tabDefs.length;
          else if (ev.key === 'Home') nextIdx = 0;
          else if (ev.key === 'End') nextIdx = tabDefs.length - 1;
          if (nextIdx !== null) {
            ev.preventDefault();
            const target = tabDefs[nextIdx];
            pendingTabFocusId = `tab-${target.id}`;
            window.location.hash = `#/domains/${encodeURIComponent(d.domain)}/${target.id}`;
          }
        }
      }, t.label));
    });

    screen.removeAttribute('aria-busy');
    screen.replaceChildren(
      breadcrumb,
      heading,
      renderSavedNotice(notice) || '',
      summaryGrid,
      tablist,
      buildOverviewPanel(d, activeTab === 'overview'),
      buildChecksPanel(d, activeTab === 'checks'),
      buildIncidentsPanel(d, activeTab === 'incidents')
    );

    announce(notice ? `${d.domain} schedules updated (revision ${notice.revision}).` : `Loaded domain ${d.domain}, ${activeTab} tab.`);
    const focusId = pendingTabFocusId || (sameDomain ? `tab-${activeTab}` : null);
    pendingTabFocusId = null;
    return { focusTarget: focusId ? { id: focusId } : 'heading' };
  }

  return { renderList, renderDetail, resetPaginationMemory, noteSaved, isObserved: name => observedDomains.has(name) };
}
