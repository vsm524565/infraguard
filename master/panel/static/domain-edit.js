// Saved-domain schedule editor: Edit schedules → Preview → Review changes → Audited save.
// Drafts and retry keys live in page memory for the page's lifetime (Reload view preserves
// edits; a browser hard refresh drops an unresolved retry key and reloads persisted config).
// Uncertain saves keep their exact serialized body and original expected_revision for Retry.

import { CHECKS, PRESETS, STEPS, STEP_LABELS } from './domain-setup-client.js';
import {
  BACKEND_STATUSES, CHECK_DOMAINS, FINAL_STATUSES, cloneEditDraft,
  describeLoadError, describePreviewFailure, describePreviewStatus, describeSaveIntro,
  describeSaveResult, describeSaveUnavailable, describeUnresolvedNotice,
  diffDraft, editDraftJson, newRequestId, updateBody
} from './domain-edit-client.js';

const EDIT_STEPS = ['schedules', 'review'];
const EDIT_STEP_LABELS = { schedules: 'Edit schedules', review: 'Review changes' };
const MAX_SESSIONS = 20;

function messagesFor(errors, path) {
  if (!errors) return [];
  return errors.filter(m => m.startsWith(`${path}:`) || m.startsWith(`${path}.`));
}

export function createDomainEditController({ editClient, saveClient, onEdited, el, pill, announce, screen, getLastDomainsHash }) {
  const sessions = new Map();
  let activeDomain = null;

  function getSession(domain) {
    if (!sessions.has(domain)) {
      if (sessions.size >= MAX_SESSIONS) {
        const oldest = sessions.keys().next().value;
        const old = sessions.get(oldest);
        if (old && !old.saving && !(old.attempt && old.attempt.unresolved)) sessions.delete(oldest);
      }
      sessions.set(domain, {
        domain, loaded: null, loadError: null, loading: false, step: 0,
        draft: null, outcome: null, pending: null, requestSeq: 0, attempt: null, saving: false
      });
    }
    return sessions.get(domain);
  }

  function hasDraft(domain) {
    const s = sessions.get(domain);
    if (!s || !s.loaded || !s.draft) return false;
    return s.saving || Boolean(s.attempt && s.attempt.unresolved) || diffDraft(s.loaded.draft, s.draft).hasChanges;
  }

  const isCurrentOutcome = s => Boolean(s.outcome && s.draft && s.outcome.json === editDraftJson(s.draft));
  const stepErrors = (s, key) => (s.outcome && s.outcome.kind === 'result' ? (s.outcome.result.errors[key] || []) : []);
  const allEditErrors = s => STEPS.flatMap(k => stepErrors(s, k));
  const checkErrors = (s, name) => [...stepErrors(s, 'schedules'), ...stepErrors(s, 'review')]
    .filter(m => m.startsWith(`checks.${name}:`) || m.startsWith(`checks.${name}.`) || m.startsWith(`${s.domain} ${name} `));

  const hasUnresolved = s => Boolean(s.attempt && s.attempt.unresolved);
  const draftMatchesUnresolved = s => Boolean(hasUnresolved(s) && s.draft && s.attempt.json === editDraftJson(s.draft));
  const unresolvedDiverged = s => Boolean(hasUnresolved(s) && s.draft && s.attempt.json !== editDraftJson(s.draft));

  function attemptForReview(s) {
    const a = s.attempt;
    if (!a || !s.draft || a.domain !== s.domain) return null;
    if (a.unresolved) return a.json === editDraftJson(s.draft) ? a : null;
    return s.outcome && a.json === s.outcome.json && s.loaded && a.baseRevision === s.loaded.revision ? a : null;
  }

  const stateDrift = s => Boolean(s.loaded && s.outcome && s.outcome.state && s.outcome.state.kind === 'state' && s.outcome.state.saving && s.outcome.state.revision !== s.loaded.revision);
  const savingEnabled = s => Boolean(s.outcome && s.outcome.state && s.outcome.state.kind === 'state' && s.outcome.state.saving);

  function canSave(s) {
    if (!s.loaded || !s.draft || unresolvedDiverged(s)) return false;
    if (draftMatchesUnresolved(s)) return !s.attempt.final;
    if (!isCurrentOutcome(s) || s.outcome.kind !== 'result' || !s.outcome.result.valid || !savingEnabled(s)) return false;
    return diffDraft(s.loaded.draft, s.draft).hasChanges && !stateDrift(s);
  }

  const fieldId = path => `edit-${path.replace(/[^a-z0-9_]/gi, '-')}`;

  function focusRegion(selector) {
    const region = screen.querySelector(selector);
    if (region && (!document.activeElement || document.activeElement === document.body)) {
      region.tabIndex = -1;
      region.focus();
    }
  }

  function field(s, label, control, path, hint) {
    const stepKey = (path === 'domain' || path === 'include_www') ? 'domain' : 'schedules';
    const messages = messagesFor(stepErrors(s, stepKey), path);
    const ids = [];
    const hintNode = hint ? el('small', { id: `${fieldId(path)}-hint`, class: 'field-hint' }, hint) : null;
    if (hintNode) ids.push(hintNode.id);
    const errorNode = messages.length ? el('ul', { id: `${fieldId(path)}-error`, class: 'field-error' }, ...messages.map(m => el('li', {}, m))) : null;
    if (errorNode) { ids.push(errorNode.id); control.setAttribute('aria-invalid', 'true'); }
    if (ids.length) control.setAttribute('aria-describedby', ids.join(' '));
    control.id = control.id || fieldId(path);
    return el('div', { class: 'field' }, el('label', { for: control.id }, label), control, hintNode, errorNode);
  }

  function preservedCard(p) {
    const items = [
      ['Content marker', p.marker ? 'Configured (hidden; preserved)' : 'None'],
      ['Require HTTP redirect', p.require_http_redirect ? 'Enabled (preserved)' : 'Not set'],
      ['Require www redirect', p.require_www_redirect ? 'Enabled (preserved)' : 'Not set'],
      ['DKIM selectors', p.dkim_selectors > 0 ? `${p.dkim_selectors} configured (preserved)` : 'None']
    ];
    return el('section', { class: 'card stack-tight', 'aria-label': 'Preserved settings' },
      el('h2', {}, 'Preserved settings (kept untouched)'),
      el('dl', { class: 'kv edit-preserved' }, ...items.map(([k, v]) => el('div', {}, el('dt', {}, k), el('dd', {}, v)))));
  }

  function restoreUnresolvedDraft(s) {
    if (s.saving || !hasUnresolved(s) || !s.attempt.draft) return;
    cancelPending(s);
    s.draft = cloneEditDraft(s.attempt.draft);
    s.step = 1;
    if (!isCurrentOutcome(s)) runPreview(s, true); else draw(s, true);
    announce(`Restored unconfirmed draft prepared at revision ${s.attempt.baseRevision}. Retry save uses the exact original request.`);
  }

  function abandonUnresolved(s) {
    if (s.saving || !hasUnresolved(s)) return;
    if (!window.confirm('Abandon the preserved retry binding? The earlier update may still have saved; check Domains before starting a new save.')) return;
    s.attempt = null;
    draw(s, false);
    announce('Abandoned preserved retry binding. You can now review and save the edited draft.');
  }

  function unresolvedBanner(s) {
    if (!hasUnresolved(s)) return null;
    const diverged = unresolvedDiverged(s);
    const { title, detail } = describeUnresolvedNotice(s.attempt.baseRevision, diverged);
    if (!diverged) return el('div', { class: 'banner warn', role: 'status' }, el('div', {}, el('strong', {}, title), detail));
    return el('section', { class: 'banner warn edit-unresolved-diverged', role: 'alert' }, el('div', {},
      el('strong', {}, title), el('p', {}, detail),
      el('div', { class: 'actions' },
        el('button', { type: 'button', class: 'primary', disabled: s.saving || null, onClick: () => restoreUnresolvedDraft(s) }, 'Restore unconfirmed draft'),
        el('button', { type: 'button', class: 'danger-quiet', disabled: s.saving || null, onClick: () => abandonUnresolved(s) }, 'Abandon retry binding'),
        el('a', { class: 'btn', href: '#/domains?limit=100' }, 'Open Domains'))));
  }

  function syncUnresolvedSlot(s) {
    const slot = screen.querySelector('.edit-unresolved-slot');
    if (slot && hasUnresolved(s)) slot.replaceChildren(unresolvedBanner(s) || '');
  }

  function scheduleRow(s, check) {
    const entry = s.draft.checks[check.name];
    const messages = checkErrors(s, check.name);
    const cronEditable = entry.enabled || check.required || messages.length > 0;
    const cron = el('input', {
      type: 'text', value: entry.schedule, maxlength: '100', autocomplete: 'off', spellcheck: 'false',
      'aria-label': `${check.label} cron schedule`,
      disabled: !cronEditable || s.saving || null,
      onInput: ev => {
        entry.schedule = ev.target.value;
        const trimmed = entry.schedule.trim();
        const match = PRESETS.find(([, value]) => value === trimmed);
        select.value = trimmed === check.schedule ? 'default' : (match ? match[1] : 'custom');
        syncUnresolvedSlot(s);
      }
    });
    const select = el('select', {
      'aria-label': `${check.label} frequency`,
      disabled: !(entry.enabled || check.required) || s.saving || null,
      onChange: ev => {
        const value = ev.target.value;
        if (value === 'custom') { cron.focus(); return; }
        entry.schedule = value === 'default' ? check.schedule : value;
        cron.value = entry.schedule;
        syncUnresolvedSlot(s);
      }
    },
      el('option', { value: 'default' }, `InfraGuard default (${check.schedule})`),
      ...PRESETS.map(([label, value]) => el('option', { value }, label)),
      el('option', { value: 'custom' }, 'Custom cron')
    );
    const trimmed = entry.schedule.trim();
    select.value = trimmed === check.schedule ? 'default' : (PRESETS.some(([, v]) => v === trimmed) ? trimmed : 'custom');
    const offNote = check.required ? null
      : el('span', { class: 'subline', hidden: entry.enabled || null }, 'Disabled · typed schedule retained');
    const toggle = el('input', {
      type: 'checkbox', checked: (entry.enabled || check.required) || null,
      disabled: check.required || s.saving || null,
      'aria-label': `Enable ${check.label}`,
      onChange: ev => {
        entry.enabled = ev.target.checked;   // typed schedule is retained when off
        select.disabled = !entry.enabled || s.saving;
        cron.disabled = !(entry.enabled || messages.length > 0) || s.saving;
        if (offNote) offNote.hidden = entry.enabled;
        syncUnresolvedSlot(s);
      }
    });
    const errorId = `${fieldId(`checks.${check.name}`)}-error`;
    if (messages.length) {
      cron.setAttribute('aria-invalid', 'true');
      cron.setAttribute('aria-describedby', errorId);
    }
    return el('div', { class: 'setup-check-row', role: 'group', 'aria-label': check.label },
      el('label', { class: 'check-label' }, toggle, ` ${check.label}`,
        check.required ? el('span', { class: 'subline' }, 'Always on: determines availability') : offNote),
      select,
      cron,
      messages.length ? el('ul', { id: errorId, class: 'field-error setup-row-error' }, ...messages.map(m => el('li', {}, m))) : null
    );
  }

  function editStep(s) {
    const soleDomain = s.loaded.otherDomains === 0;
    const domainInput = el('input', {
      type: 'text', value: s.draft.domain, readonly: 'readonly', 'aria-readonly': 'true', class: 'edit-readonly'
    });
    const tzInput = el('input', {
      type: 'text', value: s.draft.timezone, maxlength: '64', autocomplete: 'off', spellcheck: 'false',
      readonly: soleDomain ? null : 'readonly', 'aria-readonly': soleDomain ? null : 'true',
      class: soleDomain ? null : 'edit-readonly', disabled: s.saving || null,
      onInput: ev => { if (soleDomain) { s.draft.timezone = ev.target.value; syncUnresolvedSlot(s); } }
    });
    const tzHint = soleDomain
      ? 'Sole configured domain: changing timezone updates the shared configuration file.'
      : `Shared across ${s.loaded.otherDomains + 1} configured domains (${s.loaded.otherDomains} other${s.loaded.otherDomains === 1 ? '' : 's'}); timezone is read-only so other domains are not rescheduled.`;
    const unresolvedSlot = el('div', { class: 'edit-unresolved-slot' }, unresolvedBanner(s) || '');
    const errs = allEditErrors(s);
    const errSummary = errs.length
      ? el('section', { class: 'banner warn', role: 'status' }, el('div', {},
          el('strong', {}, `The last preview found ${errs.length} problem${errs.length === 1 ? '' : 's'}`),
          el('ul', { class: 'issue-list' }, ...errs.map(m => el('li', {}, m)))))
      : null;
    return el('div', { class: 'stack-tight' },
      unresolvedSlot,
      errSummary,
      el('div', { class: 'card stack-tight' },
        field(s, 'Domain name', domainInput, 'domain', 'Domain identity is immutable and cannot be renamed.'),
        el('label', { class: 'check-label' },
          el('input', {
            type: 'checkbox', id: fieldId('include_www'), checked: s.draft.include_www || null, disabled: s.saving || null,
            onChange: ev => { s.draft.include_www = ev.target.checked; syncUnresolvedSlot(s); }
          }),
          ' Also check the www hostname')
      ),
      el('div', { class: 'card' }, field(s, 'Timezone', tzInput, 'timezone', tzHint)),
      el('div', { class: 'card' }, ...CHECKS.map(c => scheduleRow(s, c))),
      preservedCard(s.loaded.preserved),
      el('p', { class: 'muted' }, 'Five-field cron. Preview validates the complete draft and shows next runs before any save.')
    );
  }

  const changePill = state => (state === 'enabling' ? pill('Enabling', 'ok')
    : state === 'disabling' ? pill('Disabling', 'warning')
    : state === 'changed' ? pill('Changed', 'acknowledged') : pill('Unchanged', 'closed'));

  function runsCell(s, name, result) {
    const configured = result && result.config && result.config.checks[name];
    const enabled = configured ? configured.enabled : (s.draft.checks[name].enabled || name === 'https');
    if (!enabled) return el('span', { class: 'muted' }, 'Disabled · no runs');
    const runs = result && result.runs ? result.runs[name] : null;
    if (!runs) return el('span', { class: 'muted' }, 'Not previewed');
    if (!runs.length) return el('span', { class: 'muted' }, 'No run in the preview window');
    return el('ul', { class: 'setup-runs tabular' }, ...runs.map(r =>
      el('li', {}, r.local || r.slot, r.local ? el('span', { class: 'subline mono' }, r.slot) : null)));
  }

  function diffView(s, previewResult) {
    const diff = diffDraft(s.loaded.draft, s.draft);
    const fmtCheck = c => (c.enabled ? c.schedule : `Disabled (keeps ${c.schedule})`);
    const rows = diff.checks.map(c => el('tr', { role: 'row', class: c.state === 'unchanged' ? null : 'edit-diff-changed' },
      el('td', { role: 'cell', 'data-label': 'Check' }, el('strong', {}, c.label), el('span', { class: 'subline mono' }, c.name)),
      el('td', { role: 'cell', 'data-label': 'Current', class: 'mono' }, fmtCheck(c.before)),
      el('td', { role: 'cell', 'data-label': 'Proposed', class: 'mono' }, fmtCheck(c.after)),
      el('td', { role: 'cell', 'data-label': 'Change' }, changePill(c.state)),
      el('td', { role: 'cell', 'data-label': 'Next runs (local, then UTC)' }, runsCell(s, c.name, previewResult))
    ));
    return el('div', { class: 'stack-tight' },
      el('div', { class: 'card' },
        el('h2', {}, 'Current vs proposed settings'),
        el('dl', { class: 'kv' },
          el('div', {}, el('dt', {}, 'Domain'), el('dd', { class: 'mono' }, s.domain)),
          el('div', {}, el('dt', {}, 'Revision'), el('dd', {}, diff.hasChanges
            ? `Loaded rev ${s.loaded.revision} → proposed rev ${s.loaded.revision + 1}` : `Loaded rev ${s.loaded.revision} (no changes)`)),
          el('div', {}, el('dt', {}, 'Include www'),
            el('dd', {}, `${diff.includeWww.before ? 'Yes' : 'No'} → ${diff.includeWww.after ? 'Yes' : 'No'} `,
              changePill(diff.includeWww.changed ? 'changed' : 'unchanged'))),
          el('div', {}, el('dt', {}, 'Timezone'),
            el('dd', {}, `${diff.timezone.before} → ${diff.timezone.after || '(empty)'} `,
              changePill(diff.timezone.changed ? 'changed' : 'unchanged')))
        )
      ),
      el('div', { class: 'card', style: 'padding:0;overflow:hidden' },
        el('div', { class: 'table-wrap' },
          el('table', { class: 'responsive-table', role: 'table', 'aria-label': 'Current and proposed check schedules' },
            el('thead', { role: 'rowgroup' }, el('tr', { role: 'row' },
              el('th', { scope: 'col', role: 'columnheader' }, 'Check'),
              el('th', { scope: 'col', role: 'columnheader' }, 'Current'),
              el('th', { scope: 'col', role: 'columnheader' }, 'Proposed'),
              el('th', { scope: 'col', role: 'columnheader' }, 'Change'),
              el('th', { scope: 'col', role: 'columnheader' }, 'Next runs (local, then UTC)'))),
            el('tbody', { role: 'rowgroup' }, ...rows))))
    );
  }

  function previewFailureView(o, unresolved) {
    const info = describePreviewFailure(o, unresolved);
    return el('div', { class: 'banner err', role: 'alert' }, el('div', {},
      info.status ? el('div', { class: 'pill-row', style: 'margin-bottom:6px' }, pill(`HTTP ${info.status} · ${info.code}`, 'critical')) : null,
      el('strong', {}, info.title), info.status ? el('p', { class: 'muted' }, info.detail) : info.detail));
  }

  const saveUnavailableNote = (st, unresolved) => el('p', { class: 'muted' }, describeSaveUnavailable(st, unresolved));

  function saveResultView(s, a) {
    const info = describeSaveResult(a);
    if (!info) return null;
    const { r, title, detail, cls, showReload, showDomains } = info;
    return el('div', { class: `banner ${cls}`, role: 'alert' }, el('div', {},
      r.status ? el('div', { class: 'pill-row', style: 'margin-bottom:6px' }, pill(`HTTP ${r.status} · ${r.code}`, cls === 'err' ? 'critical' : 'warning')) : null,
      el('strong', {}, title), el('p', {}, detail),
      el('div', { class: 'actions' },
        showReload ? el('button', { type: 'button', class: 'primary', disabled: s.saving || null, onClick: () => reloadCurrent(s, true) }, 'Reload current schedules') : null,
        showDomains ? el('a', { class: 'btn', href: '#/domains?limit=100' }, 'Open Domains') : null)));
  }

  function saveSection(s) {
    if (s.pending) return null;
    if (unresolvedDiverged(s)) {
      return el('section', { class: 'card stack-tight edit-save', 'aria-labelledby': 'edit-save-title' },
        el('h2', { id: 'edit-save-title' }, 'Save'),
        unresolvedBanner(s));
    }
    const matchingUnresolved = draftMatchesUnresolved(s);
    if (!matchingUnresolved && (!isCurrentOutcome(s) || s.outcome.kind !== 'result')) return null;
    if (!matchingUnresolved && !savingEnabled(s)) return saveUnavailableNote(s.outcome.state, false);
    const diff = diffDraft(s.loaded.draft, s.draft);
    const a = attemptForReview(s);
    if (!matchingUnresolved && !diff.hasChanges && !(a && a.result)) {
      return el('section', { class: 'card edit-save', 'aria-labelledby': 'edit-save-title' },
        el('h2', { id: 'edit-save-title' }, 'Save'),
        el('div', { class: 'banner info', role: 'status' }, 'No changes to save; proposed schedules match the saved configuration.'));
    }
    if (!matchingUnresolved && !s.outcome.result.valid && !(a && a.result)) return null;
    const liveState = s.outcome && s.outcome.state;
    const liveRev = liveState && liveState.kind === 'state' && liveState.saving ? liveState.revision : null;
    const drifted = !matchingUnresolved && stateDrift(s);
    const intro = describeSaveIntro(s.domain, s.loaded.revision, matchingUnresolved ? a : null, liveRev);
    let actionBtn = null;
    if (drifted) actionBtn = el('button', { type: 'button', class: 'primary', disabled: s.saving || null, onClick: () => reloadCurrent(s, true) }, 'Reload current schedules');
    else if (a && a.final) actionBtn = a.result && a.result.code === 'stale_revision' ? null : el('button', { type: 'button', class: 'primary', disabled: s.saving || null, onClick: () => runPreview(s) }, 'Preview again');
    else if (canSave(s)) actionBtn = el('button', { type: 'button', class: 'primary', disabled: s.saving || null, onClick: () => runSave(s) }, s.saving ? 'Saving…' : (a && a.result ? 'Retry save' : 'Save changes'));
    return el('section', { class: 'card stack-tight edit-save', 'aria-labelledby': 'edit-save-title', 'aria-busy': s.saving ? 'true' : null },
      el('h2', { id: 'edit-save-title' }, 'Save'),
      el('p', {}, intro, 'Preserved settings stay untouched. No crontab is changed and no notification is sent.'),
      matchingUnresolved && !savingEnabled(s) && liveState ? saveUnavailableNote(liveState, true) : null,
      drifted ? el('div', { class: 'banner warn', role: 'alert' }, el('div', {},
        el('strong', {}, 'Saved configuration changed before save. '),
        `Schedules were loaded at revision ${s.loaded.revision}, but the configuration is now revision ${liveRev}. Reload current schedules and review again before saving.`)) : null,
      s.saving ? el('div', { class: 'banner info', role: 'status' }, 'Saving… Keep this page open; the answer can take up to 30 seconds.') : saveResultView(s, a),
      actionBtn ? el('div', { class: 'actions' }, actionBtn) : null,
      el('p', { class: 'muted' }, 'Drafts and retry keys live in page memory; a browser hard refresh drops an unresolved retry key.')
    );
  }

  function reviewStep(s) {
    const previewRes = isCurrentOutcome(s) && s.outcome.kind === 'result' ? s.outcome.result : null;
    const unresolved = hasUnresolved(s);
    const status = el('div', { class: 'edit-preview stack-tight', 'aria-live': 'polite' });
    if (s.pending) {
      status.setAttribute('aria-busy', 'true');
      status.append(el('div', { class: 'banner info', role: 'status' }, 'Checking proposed schedules with the Master… This can take up to 15 seconds.'));
    } else if (isCurrentOutcome(s)) {
      if (s.outcome.kind === 'result') {
        const res = s.outcome.result;
        const problems = STEPS.filter(k => (res.errors[k] || []).length);
        const info = describePreviewStatus(res.valid, unresolved);
        status.append(el('div', { class: `banner ${res.valid ? 'info' : 'warn'}`, role: res.valid ? 'status' : 'alert' },
          el('div', {}, el('strong', {}, info.title), info.detail)));
        if (problems.length) {
          status.append(el('div', { class: 'card' },
            el('h2', {}, 'Validation problems'),
            ...problems.map(k => el('section', { class: 'setup-problem', 'aria-label': `${STEP_LABELS[k]} problems` },
              el('div', { class: 'heading' }, el('h3', {}, `${STEP_LABELS[k]} (${res.errors[k].length})`),
                el('button', { type: 'button', onClick: () => go(s, 0) }, 'Edit schedules')),
              el('ul', { class: 'issue-list' }, ...res.errors[k].map(m => el('li', {}, m)))
            ))
          ));
        }
      } else {
        status.append(previewFailureView(s.outcome, unresolved));
      }
    }
    return el('div', { class: 'stack-tight' },
      diffView(s, previewRes),
      preservedCard(s.loaded.preserved),
      status,
      saveSection(s)
    );
  }

  async function runPreview(s, focusHeading = false) {
    if (s.saving || !s.draft) return;
    cancelPending(s);
    const json = editDraftJson(s.draft);
    const controller = new AbortController();
    const seq = ++s.requestSeq;
    s.pending = { controller, json };
    if (activeDomain === s.domain) draw(s, focusHeading);
    announce('Checking proposed schedules with the Master.');
    let previewRes; let stateRes;
    try { [previewRes, stateRes] = await Promise.all([editClient.preview(s.draft, controller.signal), saveClient.state(controller.signal)]); }
    catch (err) {
      if (seq === s.requestSeq) s.pending = null;
      if (err && err.name === 'AbortError') return;
      previewRes = stateRes = { kind: 'network' };
    }
    if (seq !== s.requestSeq) return;
    s.pending = null;
    s.outcome = { ...previewRes, json, state: stateRes };
    if (s.attempt && s.attempt.final) s.attempt = null;
    if (activeDomain !== s.domain || EDIT_STEPS[s.step] !== 'review') return;
    draw(s, false);
    focusRegion('.edit-preview');
    announce(previewRes.kind === 'result'
      ? (previewRes.result.valid ? `Preview finished: proposed changes are valid.${canSave(s) ? ' Save is available.' : ''}` : 'Preview finished with validation problems.')
      : (hasUnresolved(s) ? `Preview did not complete. ${CHECK_DOMAINS}` : 'Preview did not complete. Your edits are kept.'));
  }

  async function runSave(s) {
    if (s.saving || !canSave(s)) return;
    let a = attemptForReview(s);
    if (a && a.final) return;
    if (!a) {
      const requestId = newRequestId();
      a = s.attempt = {
        requestId, domain: s.domain, json: s.outcome.json, baseRevision: s.loaded.revision,
        draft: cloneEditDraft(s.draft),
        body: updateBody(requestId, s.loaded.revision, s.domain, s.outcome.json),
        result: null, final: false, unresolved: false
      };
    }
    s.saving = true;
    if (activeDomain === s.domain) draw(s, false);
    announce(`Saving schedule changes for ${s.domain}.`);
    let result;
    try { result = await editClient.update(a.body); } catch { result = { kind: 'network' }; }
    s.saving = false;
    if (result.kind === 'saved' || result.kind === 'duplicate') { sessions.delete(s.domain); onEdited(result, activeDomain === s.domain); return; }
    a.result = result;
    const refusal = result.kind === 'refused' && FINAL_STATUSES.includes(result.status);
    a.final = refusal && (!a.unresolved || BACKEND_STATUSES.includes(result.status));
    if (!refusal && result.kind !== 'too_large') a.unresolved = true;
    if (result.kind === 'refused' && result.status === 422 && s.outcome && s.outcome.json === a.json && s.outcome.kind === 'result') {
      const merged = { ...result.errors };
      if (!STEPS.some(k => (merged[k] || []).length)) merged.review = [result.message];
      s.outcome = { ...s.outcome, result: { ...s.outcome.result, valid: false, errors: merged } };
    }
    if (activeDomain !== s.domain || EDIT_STEPS[s.step] !== 'review') {
      announce(`Schedule update for ${s.domain} did not complete. Reopen Edit schedules to inspect.`);
      return;
    }
    draw(s, false);
    focusRegion('.edit-save');
    announce(a.unresolved && refusal ? `The update was refused. ${CHECK_DOMAINS}`
      : a.final ? 'The update was refused. Nothing was saved.' : 'The update is not confirmed. Retry save reuses the exact same request.');
  }

  function cancelPending(s) {
    if (s.pending) { s.pending.controller.abort(); s.pending = null; s.requestSeq += 1; }
  }

  function go(s, index) {
    if (index === s.step || s.saving) return;
    if (EDIT_STEPS[s.step] === 'review') cancelPending(s);
    s.step = index;
    if (EDIT_STEPS[s.step] === 'review' && !isCurrentOutcome(s)) runPreview(s, true);
    else draw(s, true);
  }

  async function reloadCurrent(s, force = false) {
    if (s.saving) return;
    if (!force && hasDraft(s.domain)) {
      const msg = hasUnresolved(s)
        ? 'Reload current schedules from the Master? An earlier update was not confirmed and may still have saved; reloading drops its retry key.'
        : 'Reload current schedules from the Master and discard your unsaved edits?';
      if (!window.confirm(msg)) return;
    }
    cancelPending(s);
    Object.assign(s, { loaded: null, draft: null, outcome: null, attempt: null, loadError: null, step: 0 });
    await loadEntry(s);
    if (activeDomain === s.domain) { draw(s, true); announce(s.loaded ? `Loaded current schedules for ${s.domain} at revision ${s.loaded.revision}.` : `Could not load ${s.domain}.`); }
  }

  function discard(s) {
    if (s.saving) return;
    if (!window.confirm(hasUnresolved(s)
      ? 'Discard these schedule edits? An earlier save was not confirmed and may still have been saved; check Domains.'
      : 'Discard these schedule edits? Nothing has been saved.')) return;
    cancelPending(s);
    sessions.delete(s.domain);
    window.location.hash = getLastDomainsHash();
  }

  function renderLoadError(s) {
    const e = s.loadError;
    const { title, detail, cls, canRetry } = describeLoadError(s.domain, e);
    screen.removeAttribute('aria-busy');
    screen.replaceChildren(
      el('p', {}, el('a', { class: 'link', href: getLastDomainsHash() }, '← Back to Domains')),
      el('h1', { id: 'page-title' }, `Edit schedules · ${s.domain}`),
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
      screen.setAttribute('aria-busy', 'true');
      screen.replaceChildren(
        el('p', {}, el('a', { class: 'link', href: getLastDomainsHash() }, '← Back to Domains')),
        el('h1', { id: 'page-title' }, `Edit schedules · ${s.domain}`),
        el('div', { class: 'banner info', role: 'status' }, 'Loading saved domain schedules…')
      );
      return;
    }
    if (s.loadError || !s.loaded) { renderLoadError(s); return; }
    const key = EDIT_STEPS[s.step];
    const errCount = allEditErrors(s).length;
    const stepper = el('nav', { 'aria-label': 'Edit schedules steps' },
      el('ol', { class: 'setup-steps' }, ...EDIT_STEPS.map((k, idx) => el('li', {},
        el('button', {
          type: 'button', class: 'link-button', 'aria-current': idx === s.step ? 'step' : null,
          disabled: s.saving || null, onClick: () => go(s, idx)
        }, `${idx + 1}. ${EDIT_STEP_LABELS[k]}`, k === 'schedules' && errCount ? el('span', { class: 'pill warning' }, `${errCount} issue${errCount === 1 ? '' : 's'}`) : null)
      )))
    );
    const actions = el('div', { class: 'actions setup-actions' },
      s.step > 0 ? el('button', { type: 'button', disabled: s.saving || null, onClick: () => go(s, 0) }, 'Back to edit') : null,
      key === 'schedules'
        ? el('button', { type: 'submit', class: 'primary', disabled: s.saving || null }, 'Preview changes')
        : el('button', { type: 'button', disabled: s.pending || s.saving ? true : null, onClick: () => runPreview(s) },
            s.outcome ? 'Run preview again' : 'Run preview'),
      el('button', { type: 'button', disabled: s.saving || null, onClick: () => reloadCurrent(s, false) }, 'Reload current schedules'),
      el('a', { class: 'btn', href: getLastDomainsHash() }, 'Back to Domains (keep edits)'),
      el('button', { type: 'button', class: 'danger-quiet', disabled: s.saving || null, onClick: () => discard(s) }, 'Discard edits')
    );
    const body = key === 'schedules' ? editStep(s) : reviewStep(s);
    const form = el('form', {
      class: 'setup-form', novalidate: 'novalidate',
      onSubmit: ev => { ev.preventDefault(); if (key === 'schedules') go(s, 1); }
    }, body, actions);
    screen.removeAttribute('aria-busy');
    screen.replaceChildren(
      el('p', {}, el('a', { class: 'link', href: getLastDomainsHash() }, '← Back to Domains')),
      el('div', { class: 'heading' },
        el('div', {},
          el('h1', { id: 'page-title' }, key === 'review' ? `Review schedule changes · ${s.domain}` : `Edit schedules · ${s.domain}`),
          el('p', { class: 'muted mono' }, `GET /api/v1/panel/domains/setup/entry/${s.domain} · rev ${s.loaded.revision}`)),
        pill(`Rev ${s.loaded.revision}`, 'open')),
      stepper,
      form
    );
    if (focus) {
      const h1 = screen.querySelector('#page-title');
      if (h1) { h1.tabIndex = -1; h1.focus(); }
      announce(`Edit schedules for ${s.domain}, step ${s.step + 1} of 2: ${EDIT_STEP_LABELS[key]}.`);
    }
  }

  async function loadEntry(s, signal) {
    s.loading = true; s.loadError = null;
    if (activeDomain === s.domain) draw(s, false);
    let res;
    try { res = await editClient.entry(s.domain, signal); } catch (err) {
      s.loading = false; if (err && err.name === 'AbortError') return; res = { kind: 'network' };
    }
    s.loading = false;
    if (res.kind === 'entry') { s.loaded = res; s.draft = cloneEditDraft(res.draft); s.loadError = null; }
    else s.loadError = res;
  }

  async function render(domain, signal) {
    const s = getSession(domain);
    activeDomain = domain;
    if (signal) signal.addEventListener('abort', () => { if (activeDomain === domain) activeDomain = null; if (EDIT_STEPS[s.step] === 'review') cancelPending(s); }, { once: true });
    if (!s.loaded) { await loadEntry(s, signal); if (signal && signal.aborted) return null; }
    draw(s, false);
    if (s.loaded && EDIT_STEPS[s.step] === 'review' && !s.pending && !s.saving && !isCurrentOutcome(s)) runPreview(s);
    return { focusTarget: 'heading' };
  }

  return { render, hasDraft };
}
