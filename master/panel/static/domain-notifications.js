// Saved-domain notification preferences UI: View & Edit → Review changes → Audited Save.
// Drafts and retry keys live in page memory (Reload view preserves edits; browser hard refresh
// drops an unresolved retry key). Saving sends no Telegram message and offers no delivery test.

import {
  BACKEND_STATUSES, CHECK_DOMAINS, FINAL_STATUSES,
  cloneNotifyDraft, describeHistoricalRuntime, describeLoadError, describeRuntimeEvidence,
  describeSaveResult, effectiveRuntime, fmtDestinationSummary, freshUntil, isKnownNoOp,
  newRequestId, proposedDestinationSummary, saveNotifyBody, seedNotifyDraft, settingsJson,
  unavailableRuntime, validateNotifyDraft
} from './domain-notifications-client.js';

const NOTIFY_STEPS = ['edit', 'review'];
const NOTIFY_STEP_LABELS = { edit: 'Notification preferences', review: 'Review changes' };
const MAX_SESSIONS = 20;

// Monotonic clock and timers; tests inject deterministic ones.
const DEFAULT_CLOCK = {
  now: () => performance.now(),
  setTimeout: (fn, ms) => window.setTimeout(fn, ms),
  clearTimeout: id => window.clearTimeout(id)
};

export function createDomainNotificationsController({ notifyClient, onSaved, el, pill, announce, screen, getLastDomainsHash, clock = DEFAULT_CLOCK }) {
  const sessions = new Map();
  let activeDomain = null;
  let expiryTimer = null;

  function getSession(domain) {
    if (!sessions.has(domain)) {
      if (sessions.size >= MAX_SESSIONS) {
        const oldest = sessions.keys().next().value;
        const old = sessions.get(oldest);
        if (old && !old.saving && !(old.attempt && old.attempt.unresolved)) sessions.delete(oldest);
      }
      sessions.set(domain, {
        domain, loaded: null, loadError: null, loading: false, refreshing: false,
        snapshot: null, refreshFailure: null, step: 0, draft: null, validationErrors: [],
        attempt: null, saving: false, refreshController: null
      });
    }
    return sessions.get(domain);
  }

  const hasUnresolved = s => Boolean(s.attempt && s.attempt.unresolved);
  const draftMatchesUnresolved = s => Boolean(hasUnresolved(s) && s.draft && s.attempt.json === settingsJson(s.draft));
  const unresolvedDiverged = s => Boolean(hasUnresolved(s) && s.draft && s.attempt.json !== settingsJson(s.draft));

  function hasDraft(domain) {
    const s = sessions.get(domain);
    if (!s || !s.loaded || !s.draft) return false;
    return s.saving || hasUnresolved(s) || !isKnownNoOp(s.loaded, s.draft);
  }

  function attemptForReview(s) {
    const a = s.attempt;
    if (!a || !s.draft || a.domain !== s.domain) return null;
    if (a.unresolved) return a.json === settingsJson(s.draft) ? a : null;
    return s.loaded && a.json === settingsJson(s.draft) && a.baseRevision === s.loaded.revision ? a : null;
  }

  // The last successful GET (initial load or refresh) and when it arrived. A later failed
  // refresh keeps it only as history; its revision still guards new saves against drift.
  const takeSnapshot = (s, res) => { s.snapshot = { data: res, receivedAt: clock.now() }; s.refreshFailure = null; };
  const liveDrifted = s => Boolean(s.loaded && s.snapshot && s.snapshot.data.revision !== s.loaded.revision);

  // The runtime evidence to display now: unavailable after a failed refresh, otherwise the
  // last snapshot aged to this moment (fresh evidence expires; nothing is ever upgraded).
  function currentRuntime(s) {
    if (s.refreshFailure) return unavailableRuntime();
    return effectiveRuntime(s.snapshot.data.runtime, s.snapshot.receivedAt, clock.now());
  }

  function cancelExpiry() {
    if (expiryTimer !== null) { clock.clearTimeout(expiryTimer); expiryTimer = null; }
  }

  // While fresh evidence is on screen, redraw its card the moment it expires.
  function scheduleExpiry(s) {
    cancelExpiry();
    if (activeDomain !== s.domain || !s.snapshot || s.refreshFailure) return;
    const until = freshUntil(s.snapshot.data.runtime, s.snapshot.receivedAt);
    if (until === null || clock.now() > until) return;   // not fresh, or already shown as expired
    const delay = Math.max(0, Math.ceil(until - clock.now()) + 1);
    const snapshot = s.snapshot;
    expiryTimer = clock.setTimeout(() => {
      expiryTimer = null;
      if (activeDomain !== s.domain || s.snapshot !== snapshot) return;
      if (currentRuntime(s).evidence === 'fresh') { scheduleExpiry(s); return; }
      updateRuntimeCard(s);
      announce(`Runtime evidence for ${s.domain} is now over 120 seconds old. Adoption and delivery are unknown until you refresh status.`);
    }, delay);
  }

  function updateRuntimeCard(s) {
    const old = screen.querySelector('.notify-runtime');
    if (!old) return;
    const hadFocus = old.contains(document.activeElement);
    const card = runtimeCard(s);
    old.replaceWith(card);
    if (hadFocus) {
      const button = card.querySelector('.notify-refresh');
      if (button) button.focus();
    }
  }

  function canSave(s) {
    if (!s.loaded || !s.draft || unresolvedDiverged(s)) return false;
    if (draftMatchesUnresolved(s)) return !s.attempt.final;
    if (validateNotifyDraft(s.loaded, s.draft).length > 0) return false;
    if (isKnownNoOp(s.loaded, s.draft) || liveDrifted(s)) return false;
    const a = attemptForReview(s);
    return !(a && a.final);
  }

  function focusRegion(selector) {
    const region = screen.querySelector(selector);
    if (region && (!document.activeElement || document.activeElement === document.body)) {
      region.tabIndex = -1;
      region.focus();
    }
  }

  function cancelRefresh(s) {
    if (s.refreshController) { s.refreshController.abort(); s.refreshController = null; s.refreshing = false; }
  }

  function restoreUnresolvedDraft(s) {
    if (s.saving || !hasUnresolved(s) || !s.attempt.draft) return;
    cancelRefresh(s);
    s.draft = cloneNotifyDraft(s.attempt.draft);
    s.validationErrors = [];
    s.step = 1;
    draw(s, true);
    announce(`Restored unconfirmed notification draft prepared at revision ${s.attempt.baseRevision}. Retry save uses the exact original request.`);
  }

  function abandonUnresolved(s) {
    if (s.saving || !hasUnresolved(s)) return;
    if (!window.confirm('Abandon the preserved retry binding? The earlier save may still have landed; reload settings or check Domains before starting a new save.')) return;
    s.attempt = null;
    draw(s, false);
    announce('Abandoned preserved retry binding. You can now review and save the edited settings.');
  }

  function unresolvedBanner(s) {
    if (!hasUnresolved(s)) return null;
    if (unresolvedDiverged(s)) {
      return el('section', { class: 'banner warn notify-unresolved-diverged', role: 'alert' }, el('div', {},
        el('strong', {}, 'Unconfirmed save retry binding preserved. '),
        el('p', {}, `You changed these settings while an earlier save (prepared at revision ${s.attempt.baseRevision}) is still unconfirmed and may have saved. Restore that draft to retry the exact original request, or abandon the retry binding after checking Domains.`),
        el('div', { class: 'actions' },
          el('button', { type: 'button', class: 'primary', disabled: s.saving || null, onClick: () => restoreUnresolvedDraft(s) }, 'Restore unconfirmed draft'),
          el('button', { type: 'button', class: 'danger-quiet', disabled: s.saving || null, onClick: () => abandonUnresolved(s) }, 'Abandon retry binding'),
          el('a', { class: 'btn', href: '#/domains?limit=100' }, 'Open Domains'))));
    }
    return el('div', { class: 'banner warn', role: 'status' }, el('div', {},
      el('strong', {}, 'An earlier notification save for this domain is still unconfirmed. '),
      `Keep this draft to retry the exact request prepared at revision ${s.attempt.baseRevision}; editing pauses new saves until you restore or abandon the retry binding.`));
  }

  function syncUnresolvedSlot(s) {
    const slot = screen.querySelector('.notify-unresolved-slot');
    if (slot && hasUnresolved(s)) slot.replaceChildren(unresolvedBanner(s) || '');
  }

  function runtimeCard(s) {
    const source = s.snapshot.data;
    const rt = currentRuntime(s);
    const info = describeRuntimeEvidence(rt, source.revision);
    const failure = s.refreshFailure;
    return el('section', {
      class: 'card stack-tight notify-runtime', 'aria-label': 'Saved preferences and runtime evidence',
      'data-evidence': rt.evidence
    },
      el('div', { class: 'heading' },
        el('h2', {}, 'Saved settings, runtime adoption & delivery evidence'),
        el('button', { type: 'button', class: 'notify-refresh', disabled: s.refreshing || s.saving || null, onClick: () => refreshStatus(s) },
          s.refreshing ? 'Refreshing status…' : 'Refresh status')),
      el('div', { class: 'stats notify-runtime-grid' },
        el('div', { class: 'card stat-card' },
          el('span', { class: 'muted' }, failure ? '1. Saved preferences (last successful status)' : '1. Saved preferences'),
          el('div', { class: 'pill-row', style: 'margin-top:6px' },
            pill(source.configured ? `Rev ${source.revision} · ${source.settings.mode}` : 'Rev 0 · inherit', source.configured ? 'acknowledged' : 'open')),
          el('span', { class: 'subline' }, source.configured
            ? `Connection: ${source.settings.connection} · Destination: ${fmtDestinationSummary(source.destination.kind, source.destination.masked)}`
            : 'No per-domain preference saved; global domain alerting applies.'),
          el('span', { class: 'subline' }, 'Delivery verification: not tested (saving never sends a Telegram message).')),
        el('div', { class: 'card stat-card' },
          el('span', { class: 'muted' }, '2. Runtime adoption'),
          el('div', { class: 'pill-row', style: 'margin-top:6px' },
            pill(info.evidencePill.label, info.evidencePill.cls),
            pill(info.adoptionPill.label, info.adoptionPill.cls)),
          el('span', { class: 'subline' }, info.evidenceDetail),
          el('span', { class: 'subline' }, info.adoptionDetail)),
        el('div', { class: 'card stat-card' },
          el('span', { class: 'muted' }, '3. Delivery evidence'),
          el('div', { class: 'pill-row', style: 'margin-top:6px' }, pill(info.deliveryPill.label, info.deliveryPill.cls)),
          el('span', { class: 'subline' }, info.deliveryDetail),
          rt.queued !== null ? el('span', { class: 'subline tabular' }, `Current destination queued: ${rt.queued}`) : null,
          rt.earlier_queued !== null && rt.earlier_queued > 0
            ? el('span', { class: 'subline tabular' }, `Earlier destination queued: ${rt.earlier_queued} (bound at queue time)`) : null)
      ),
      failure
        ? (() => {
            const err = describeLoadError(s.domain, failure.error, hasUnresolved(s));
            return el('div', { class: `banner ${err.cls} notify-refresh-failed`, role: 'alert' }, el('div', {},
              el('strong', {}, `Status refresh failed: ${err.title}. `),
              `Current runtime evidence is unavailable; adoption and delivery are unknown. Status refresh does not save changes. ${err.detail}`,
              el('p', { class: 'muted notify-historical' },
                describeHistoricalRuntime(source.runtime, source.revision, s.snapshot.receivedAt, clock.now()))));
          })()
        : null
    );
  }

  function editStep(s) {
    const d = s.draft;
    const isNone = d.mode === 'none';
    const hasSavedDest = s.loaded.destinationConfigured;
    const errs = s.validationErrors;
    const errSummary = errs.length
      ? el('section', { class: 'banner warn', role: 'alert', id: 'notify-errors' }, el('div', {},
          el('strong', {}, `${errs.length} problem${errs.length === 1 ? '' : 's'} to fix before saving`),
          el('ul', { class: 'issue-list' }, ...errs.map(m => el('li', {}, m)))))
      : null;

    const cap = s.loaded.capabilities;
    const modeSelect = el('select', {
      id: 'notify-mode', disabled: s.saving || null,
      onChange: ev => {
        d.mode = ev.target.value;
        if (d.mode === 'none') d.action = 'keep';
        else if (d.action === 'keep' && !hasSavedDest) d.action = 'global';
        s.validationErrors = [];
        draw(s, false);
        const sel = screen.querySelector('#notify-mode');
        if (sel) sel.focus();
      }
    },
      cap.modes.includes('telegram') ? el('option', { value: 'telegram', selected: d.mode === 'telegram' }, 'Telegram (per-domain routing)') : null,
      cap.modes.includes('none') ? el('option', { value: 'none', selected: d.mode === 'none' }, 'None (suppress per-domain alerts)') : null
    );

    const connInput = el('input', {
      id: 'notify-connection', type: 'text', value: 'default', readonly: 'readonly',
      'aria-readonly': 'true', class: 'edit-readonly'
    });

    const chatInput = el('input', {
      id: 'notify-chat-id', type: 'text', value: d.chatId, maxlength: '24', inputmode: 'numeric',
      autocomplete: 'off', spellcheck: 'false', placeholder: '-1001234567890',
      disabled: isNone || d.action !== 'replace' || s.saving || null,
      'aria-invalid': errs.length && d.action === 'replace' ? 'true' : null,
      'aria-describedby': errs.length && d.action === 'replace' ? 'notify-chat-hint notify-errors' : 'notify-chat-hint',
      onInput: ev => { d.chatId = ev.target.value; syncUnresolvedSlot(s); }
    });

    const actionDefs = [
      { value: 'keep', label: hasSavedDest ? `Keep saved destination (${fmtDestinationSummary(s.loaded.destination.kind, s.loaded.destination.masked)})` : 'Keep saved destination (none saved yet)', disabled: !cap.destinationActions.includes('keep') || (!isNone && !hasSavedDest) },
      { value: 'global', label: 'Use global Telegram chat (Master alerting.conf)', disabled: isNone || !cap.destinationActions.includes('global') },
      { value: 'replace', label: 'Replace with custom Telegram chat ID', disabled: isNone || !cap.destinationActions.includes('replace') }
    ];

    const destGroup = el('fieldset', { class: 'notify-fieldset' },
      el('legend', {}, 'Destination'),
      isNone
        ? el('p', { class: 'muted' }, 'Mode None always keeps any saved destination on disk (action: keep) so switching back to Telegram can reuse it.')
        : null,
      el('div', { class: 'notify-radio-group' }, ...actionDefs.map(opt =>
        el('label', { class: 'check-label' },
          el('input', {
            type: 'radio', name: 'notify-dest-action', value: opt.value,
            checked: d.action === opt.value || null,
            disabled: opt.disabled || s.saving || null,
            onChange: () => {
              d.action = opt.value;
              s.validationErrors = [];
              chatInput.disabled = isNone || d.action !== 'replace' || s.saving;
              if (d.action === 'replace') chatInput.focus();
              syncUnresolvedSlot(s);
            }
          }), ` ${opt.label}`)
      )),
      el('div', { class: 'field', style: 'margin-top:8px' },
        el('label', { for: 'notify-chat-id' }, 'Replacement Telegram chat ID'),
        chatInput,
        el('small', { id: 'notify-chat-hint', class: 'field-hint' },
          'Numeric chat ID written as digits (for example -1001234567890). Bot tokens are never entered here, and saved chat IDs are never shown in full.'))
    );

    return el('div', { class: 'stack-tight' },
      el('div', { class: 'notify-unresolved-slot' }, unresolvedBanner(s) || ''),
      errSummary,
      runtimeCard(s),
      el('div', { class: 'card stack-tight' },
        el('h2', {}, 'Edit notification preferences'),
        el('div', { class: 'field' },
          el('label', { for: 'notify-mode' }, 'Notification mode'),
          modeSelect,
          el('small', { class: 'field-hint' }, s.loaded.configured
            ? 'Changes apply only after you review and save.'
            : 'Currently inheriting global domain alerting (rev 0). Saving creates revision 1.')),
        el('div', { class: 'field' },
          el('label', { for: 'notify-connection' }, 'Bot connection'),
          connInput,
          el('small', { class: 'field-hint' }, 'Resolved server-side from alerting.conf; the panel never reads or displays bot tokens.')),
        destGroup
      ),
      el('p', { class: 'muted' }, 'No delivery test is available here. Saving persists preferences only and performs no Telegram or network calls.')
    );
  }

  function saveResultView(s, a) {
    const info = describeSaveResult(a);
    if (!info) return null;
    const { r, title, detail, cls, showReload, showDomains } = info;
    return el('div', { class: `banner ${cls}`, role: 'alert' }, el('div', {},
      r.status ? el('div', { class: 'pill-row', style: 'margin-bottom:6px' }, pill(`HTTP ${r.status} · ${r.code}`, cls === 'err' ? 'critical' : 'warning')) : null,
      el('strong', {}, title), el('p', {}, detail),
      el('div', { class: 'actions' },
        showReload ? el('button', { type: 'button', class: 'primary', disabled: s.saving || null, onClick: () => reloadCurrent(s, true) }, 'Reload current settings') : null,
        showDomains ? el('a', { class: 'btn', href: '#/domains?limit=100' }, 'Open Domains') : null)));
  }

  function reviewStep(s) {
    const d = s.draft;
    const curMode = s.loaded.settings.mode;
    const curDest = fmtDestinationSummary(s.loaded.destination.kind, s.loaded.destination.masked);
    const propDest = proposedDestinationSummary(s.loaded, d);
    const noOp = isKnownNoOp(s.loaded, d);
    const errs = validateNotifyDraft(s.loaded, d);
    const matchingUnresolved = draftMatchesUnresolved(s);
    const a = attemptForReview(s);
    const liveRev = s.snapshot ? s.snapshot.data.revision : null;
    const drifted = !matchingUnresolved && liveDrifted(s);

    const diffCard = el('div', { class: 'card' },
      el('h2', {}, 'Current vs proposed preferences'),
      el('dl', { class: 'kv' },
        el('div', {}, el('dt', {}, 'Domain'), el('dd', { class: 'mono' }, s.domain)),
        el('div', {}, el('dt', {}, 'Revision'), el('dd', {}, noOp ? `Loaded rev ${s.loaded.revision} (no changes)` : `Loaded rev ${s.loaded.revision} → proposed rev ${s.loaded.revision + 1}`)),
        el('div', {}, el('dt', {}, 'Mode'), el('dd', {}, `${curMode} → ${d.mode} `, pill(curMode === d.mode ? 'Unchanged' : 'Changed', curMode === d.mode ? 'closed' : 'acknowledged'))),
        el('div', {}, el('dt', {}, 'Connection'), el('dd', {}, 'default (server-resolved)')),
        el('div', {}, el('dt', {}, 'Destination'), el('dd', {}, `${curDest} → ${propDest}`))
      )
    );

    let saveCard;
    if (unresolvedDiverged(s)) {
      saveCard = el('section', { class: 'card stack-tight notify-save', 'aria-labelledby': 'notify-save-title' },
        el('h2', { id: 'notify-save-title' }, 'Save'), unresolvedBanner(s));
    } else if (!matchingUnresolved && errs.length) {
      saveCard = el('section', { class: 'card stack-tight notify-save', 'aria-labelledby': 'notify-save-title' },
        el('h2', { id: 'notify-save-title' }, 'Save'),
        el('div', { class: 'banner warn', role: 'alert' }, el('div', {},
          el('strong', {}, 'Fix validation problems before saving.'),
          el('ul', { class: 'issue-list' }, ...errs.map(m => el('li', {}, m))),
          el('div', { class: 'actions' }, el('button', { type: 'button', onClick: () => go(s, 0) }, 'Back to edit')))));
    } else if (!matchingUnresolved && noOp && !(a && a.result)) {
      saveCard = el('section', { class: 'card notify-save', 'aria-labelledby': 'notify-save-title' },
        el('h2', { id: 'notify-save-title' }, 'Save'),
        el('div', { class: 'banner info', role: 'status' }, 'No changes to save; proposed preferences already match the saved settings.'));
    } else {
      const intro = matchingUnresolved
        ? `Retry save resends the preference save for ${s.domain} prepared at revision ${a.baseRevision} with the exact same request.${liveRev !== null && a.baseRevision !== liveRev ? ` Saved preferences are now revision ${liveRev}, possibly because that save went through.` : ''} If already saved, the Master returns duplicate and never saves twice. `
        : `Save updates ${s.domain} notification preferences from revision ${s.loaded.revision} to revision ${s.loaded.revision + 1}. `;
      let actionBtn = null;
      if (drifted) actionBtn = el('button', { type: 'button', class: 'primary', disabled: s.saving || null, onClick: () => reloadCurrent(s, true) }, 'Reload current settings');
      else if (a && a.final && a.result && a.result.code !== 'stale_revision') actionBtn = el('button', { type: 'button', class: 'primary', disabled: s.saving || null, onClick: () => { s.attempt = null; draw(s, false); } }, 'Start new review');
      else if (canSave(s)) actionBtn = el('button', { type: 'button', class: 'primary', disabled: s.saving || null, onClick: () => runSave(s) }, s.saving ? 'Saving…' : (a && a.result ? 'Retry save' : 'Save preferences'));
      saveCard = el('section', { class: 'card stack-tight notify-save', 'aria-labelledby': 'notify-save-title', 'aria-busy': s.saving ? 'true' : null },
        el('h2', { id: 'notify-save-title' }, 'Save'),
        el('p', {}, intro, 'Domain schedules in domains.json stay untouched. Saving sends no Telegram message and does not test delivery.'),
        drifted ? el('div', { class: 'banner warn', role: 'alert' }, el('div', {},
          el('strong', {}, 'Saved preferences changed before save. '),
          `Loaded at revision ${s.loaded.revision}, now revision ${liveRev}. Reload current settings and review again before saving.`)) : null,
        s.saving ? el('div', { class: 'banner info', role: 'status' }, 'Saving… Keep this page open.') : saveResultView(s, a),
        actionBtn ? el('div', { class: 'actions' }, actionBtn) : null,
        el('p', { class: 'muted' }, 'Drafts and retry keys live in page memory; a browser hard refresh drops an unresolved retry key.')
      );
    }

    return el('div', { class: 'stack-tight' }, diffCard, runtimeCard(s), saveCard);
  }

  async function refreshStatus(s) {
    if (s.saving) return;
    cancelRefresh(s);
    const controller = new AbortController();
    s.refreshController = controller;
    s.refreshing = true;
    if (activeDomain === s.domain) draw(s, false);
    let res;
    try { res = await notifyClient.get(s.domain, controller.signal); }
    catch (err) {
      if (err && err.name === 'AbortError') {
        if (s.refreshController === controller) { s.refreshController = null; s.refreshing = false; }
        return;
      }
      res = { kind: 'network' };   // any other failure is shown as a failed refresh
    }
    if (s.refreshController !== controller) return;
    s.refreshController = null;
    s.refreshing = false;
    if (res.kind === 'settings') takeSnapshot(s, res);
    else s.refreshFailure = { error: res };
    if (activeDomain === s.domain) {
      draw(s, false);
      announce(res.kind === 'settings'
        ? `Refreshed notification status for ${s.domain}: revision ${res.revision}, runtime evidence ${res.runtime.evidence}.`
        : `Status refresh did not complete; runtime evidence is unavailable. ${hasUnresolved(s) ? CHECK_DOMAINS : 'Your edits are kept.'}`);
    }
  }

  async function runSave(s) {
    if (s.saving || !canSave(s)) return;
    let a = attemptForReview(s);
    if (a && a.final) return;
    if (!a) {
      const json = settingsJson(s.draft);
      const requestId = newRequestId();
      a = s.attempt = {
        requestId, domain: s.domain, json, baseRevision: s.loaded.revision,
        draft: cloneNotifyDraft(s.draft),
        body: saveNotifyBody(requestId, s.loaded.revision, json),
        result: null, final: false, unresolved: false
      };
    }
    s.saving = true;
    if (activeDomain === s.domain) draw(s, false);
    announce(`Saving notification preferences for ${s.domain}.`);
    let result;
    try { result = await notifyClient.save(s.domain, a.body); } catch { result = { kind: 'network' }; }
    s.saving = false;
    if (result.kind === 'saved' || result.kind === 'duplicate') {
      sessions.delete(s.domain);
      onSaved(result, activeDomain === s.domain);
      return;
    }
    a.result = result;
    const refusal = result.kind === 'refused' && FINAL_STATUSES.includes(result.status);
    a.final = refusal && (!a.unresolved || BACKEND_STATUSES.includes(result.status));
    if (!refusal && result.kind !== 'too_large') a.unresolved = true;
    if (result.kind === 'refused' && result.status === 422) {
      const serverErrs = Object.values(result.errors || {}).flat();
      s.validationErrors = serverErrs.length ? serverErrs : [result.message];
    }
    if (activeDomain !== s.domain || NOTIFY_STEPS[s.step] !== 'review') {
      announce(`Notification save for ${s.domain} did not complete. Reopen Notifications to inspect.`);
      return;
    }
    draw(s, false);
    focusRegion('.notify-save');
    announce(a.unresolved && refusal ? `The save was refused. ${CHECK_DOMAINS}`
      : a.final ? 'The save was refused. Nothing was saved.' : 'The save is not confirmed. Retry save reuses the exact same request.');
  }

  function go(s, index) {
    if (index === s.step || s.saving) return;
    if (index === 1) {
      const errs = validateNotifyDraft(s.loaded, s.draft);
      s.validationErrors = errs;
      if (errs.length && !draftMatchesUnresolved(s)) {
        draw(s, false);
        focusRegion('#notify-errors');
        announce(`Cannot review: ${errs[0]}`);
        return;
      }
    }
    s.step = index;
    draw(s, true);
  }

  async function reloadCurrent(s, force = false) {
    if (s.saving) return;
    if (!force && hasDraft(s.domain)) {
      const msg = hasUnresolved(s)
        ? 'Reload current notification settings from the Master? An earlier save was not confirmed and may still have landed; reloading drops its retry key.'
        : 'Reload current notification settings from the Master and discard your unsaved edits?';
      if (!window.confirm(msg)) return;
    }
    cancelRefresh(s);
    Object.assign(s, { loaded: null, draft: null, snapshot: null, refreshFailure: null, validationErrors: [], attempt: null, loadError: null, step: 0 });
    await loadSettings(s);
    if (activeDomain === s.domain) {
      draw(s, true);
      announce(s.loaded ? `Loaded notification settings for ${s.domain} at revision ${s.loaded.revision}.` : `Could not load notification settings for ${s.domain}.`);
    }
  }

  function discard(s) {
    if (s.saving) return;
    if (!window.confirm(hasUnresolved(s)
      ? 'Discard these notification edits? An earlier save was not confirmed and may still have landed; check Domains.'
      : 'Discard these notification edits? Nothing has been saved.')) return;
    cancelRefresh(s);
    sessions.delete(s.domain);
    window.location.hash = getLastDomainsHash();
  }

  function renderLoadError(s) {
    const e = s.loadError;
    const { title, detail, cls, canRetry } = describeLoadError(s.domain, e, false);
    screen.removeAttribute('aria-busy');
    screen.replaceChildren(
      el('p', {}, el('a', { class: 'link', href: getLastDomainsHash() }, '← Back to Domains')),
      el('h1', { id: 'page-title' }, `Notifications · ${s.domain}`),
      el('section', { class: `banner ${cls}`, role: 'alert' }, el('div', {},
        e.status ? el('div', { class: 'pill-row', style: 'margin-bottom:6px' }, pill(`HTTP ${e.status} · ${e.code}`, cls === 'err' ? 'critical' : 'warning')) : null,
        el('strong', {}, title), el('p', {}, detail),
        el('div', { class: 'actions' },
          canRetry ? el('button', { type: 'button', class: 'primary', onClick: () => reloadCurrent(s, true) }, 'Retry') : null,
          el('a', { class: 'btn', href: getLastDomainsHash() }, 'Return to Domains'))))
    );
    announce(`${title}: ${detail}`);
  }

  function draw(s, focus) {
    if (s.loading) {
      cancelExpiry();
      screen.setAttribute('aria-busy', 'true');
      screen.replaceChildren(
        el('p', {}, el('a', { class: 'link', href: getLastDomainsHash() }, '← Back to Domains')),
        el('h1', { id: 'page-title' }, `Notifications · ${s.domain}`),
        el('div', { class: 'banner info', role: 'status' }, 'Loading saved notification preferences…')
      );
      return;
    }
    if (s.loadError || !s.loaded) { cancelExpiry(); renderLoadError(s); return; }
    const key = NOTIFY_STEPS[s.step];
    const stepper = el('nav', { 'aria-label': 'Notification settings steps' },
      el('ol', { class: 'setup-steps' }, ...NOTIFY_STEPS.map((k, idx) => el('li', {},
        el('button', {
          type: 'button', class: 'link-button', 'aria-current': idx === s.step ? 'step' : null,
          disabled: s.saving || null, onClick: () => go(s, idx)
        }, `${idx + 1}. ${NOTIFY_STEP_LABELS[k]}`)
      )))
    );
    const actions = el('div', { class: 'actions setup-actions' },
      s.step > 0 ? el('button', { type: 'button', disabled: s.saving || null, onClick: () => go(s, 0) }, 'Back to edit') : null,
      key === 'edit' ? el('button', { type: 'submit', class: 'primary', disabled: s.saving || null }, 'Review changes') : null,
      el('button', { type: 'button', disabled: s.saving || null, onClick: () => reloadCurrent(s, false) }, 'Reload current settings'),
      el('a', { class: 'btn', href: getLastDomainsHash() }, 'Back to Domains (keep edits)'),
      el('button', { type: 'button', class: 'danger-quiet', disabled: s.saving || null, onClick: () => discard(s) }, 'Discard edits')
    );
    const form = el('form', {
      class: 'setup-form', novalidate: 'novalidate',
      onSubmit: ev => { ev.preventDefault(); if (key === 'edit') go(s, 1); }
    }, key === 'edit' ? editStep(s) : reviewStep(s), actions);
    screen.removeAttribute('aria-busy');
    screen.replaceChildren(
      el('p', {}, el('a', { class: 'link', href: getLastDomainsHash() }, '← Back to Domains')),
      el('div', { class: 'heading' },
        el('div', {},
          el('h1', { id: 'page-title' }, key === 'review' ? `Review notifications · ${s.domain}` : `Notifications · ${s.domain}`),
          el('p', { class: 'muted mono' }, `GET /api/v1/panel/domains/${s.domain}/notifications · rev ${s.loaded.revision}`)),
        pill(`Rev ${s.loaded.revision}`, 'open')),
      stepper,
      form
    );
    scheduleExpiry(s);
    if (focus) {
      const h1 = screen.querySelector('#page-title');
      if (h1) { h1.tabIndex = -1; h1.focus(); }
      announce(`Notifications for ${s.domain}, step ${s.step + 1} of 2: ${NOTIFY_STEP_LABELS[key]}.`);
    }
  }

  async function loadSettings(s, signal) {
    s.loading = true; s.loadError = null;
    if (activeDomain === s.domain) draw(s, false);
    let res;
    try { res = await notifyClient.get(s.domain, signal); }
    catch (err) { s.loading = false; if (err && err.name === 'AbortError') return; res = { kind: 'network' }; }
    s.loading = false;
    if (res.kind === 'settings') { s.loaded = res; s.draft = seedNotifyDraft(res); s.loadError = null; takeSnapshot(s, res); }
    else s.loadError = res;
  }

  async function render(domain, signal) {
    const s = getSession(domain);
    activeDomain = domain;
    if (signal) signal.addEventListener('abort', () => { if (activeDomain === domain) { activeDomain = null; cancelExpiry(); } cancelRefresh(s); }, { once: true });
    if (!s.loaded) { await loadSettings(s, signal); if (signal && signal.aborted) return null; }
    draw(s, false);
    return { focusTarget: 'heading' };
  }

  return { render, hasDraft };
}
