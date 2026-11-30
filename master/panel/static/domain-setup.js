// Add domain wizard: Domain → Check schedules → Notifications → Review → Save.
// The draft lives in memory for the page's lifetime, so leaving the wizard, a failed
// preview or an error never loses edits. Review asks the Master to check the draft and
// reads the configuration revision it is based on. Save is offered only for a current,
// valid review on a panel with saving enabled; it sends that base revision, and one
// request ID and body that are reused unchanged for every retry of an uncertain save.
// Nothing here changes a crontab or sends a notification.

import { CHECKS, PRESETS, STEPS, STEP_LABELS, draftJson, newDraft, safeText } from './domain-setup-client.js';
import { newRequestId, saveBody } from './domain-save-client.js';

// Refusals that the same request can never turn into a save. Anything else (pending,
// busy, unavailable, a lost answer) is uncertain: Retry save resends the same request,
// also after a new review of the same draft reads a later revision.
const FINAL_STATUSES = [400, 401, 403, 409, 413, 415, 422];
// Of those, the refusals the save backend itself gives. The others (sign-in, origin,
// CSRF, saving disabled, size, media type) are the panel's, before the backend sees the
// request, so they say nothing about an earlier try of the same request.
const BACKEND_STATUSES = [409, 422];
const CHECK_DOMAINS = 'An earlier try of this save was not confirmed and may have saved the domain; check Domains.';

// Field paths as the preview names them in its messages ("checks.tls.schedule: ...").
function messagesFor(errors, path) {
  if (!errors) return [];
  return errors.filter(m => m.startsWith(`${path}:`) || m.startsWith(`${path}.`));
}

export function createDomainSetupController({ previewClient, saveClient, onSaved, el, pill, announce, screen, getLastDomainsHash }) {
  let draft = null;
  let step = 0;
  let outcome = null;          // last preview outcome, with the draft JSON it answered and `base` (state read)
  let pending = null;          // { controller, json } while a preview runs
  let requestSeq = 0;
  // { requestId, json, baseRevision, body, result, final, unresolved } of the last save.
  // `unresolved`: some try got an uncertain answer, so the domain may already be saved.
  let attempt = null;
  let saving = false;          // a save request is in flight (never aborted)
  let active = false;          // the wizard route is on screen

  const hasDraft = () => draft !== null;
  const stepErrors = key => (outcome && outcome.kind === 'result' ? outcome.result.errors[key] : []);
  const outcomeIsCurrent = () => outcome !== null && draft !== null && outcome.json === draftJson(draft);
  const savingEnabled = () => outcome && outcome.base && outcome.base.kind === 'state' && outcome.base.saving;
  const canSave = () => outcomeIsCurrent() && outcome.kind === 'result' && outcome.result.valid && savingEnabled();
  // The save attempt for the current review: same draft and same base revision. An
  // unresolved attempt stays bound to its draft even when a new review reads a later
  // revision (possibly its own save): Retry resends its original body and request ID,
  // so the Master answers duplicate rather than a new ID saving the draft again.
  const attemptForReview = () => (attempt && outcome && attempt.json === outcome.json && outcome.base
    && (attempt.unresolved || attempt.baseRevision === outcome.base.revision) ? attempt : null);

  function fieldId(path) {
    return `setup-${path.replace(/[^a-z0-9_]/gi, '-')}`;
  }

  // A labelled control with its hint and the last preview's messages for its path.
  function field(label, control, path, hint) {
    const messages = messagesFor(stepErrors(stepKeyFor(path)), path);
    const ids = [];
    const hintNode = hint ? el('small', { id: `${fieldId(path)}-hint`, class: 'field-hint' }, hint) : null;
    if (hintNode) ids.push(hintNode.id);
    const errorNode = messages.length
      ? el('ul', { id: `${fieldId(path)}-error`, class: 'field-error' }, ...messages.map(m => el('li', {}, m)))
      : null;
    if (errorNode) {
      ids.push(errorNode.id);
      control.setAttribute('aria-invalid', 'true');
    }
    if (ids.length) control.setAttribute('aria-describedby', ids.join(' '));
    control.id = control.id || fieldId(path);
    return el('div', { class: 'field' }, el('label', { for: control.id }, label), control, hintNode, errorNode);
  }

  function stepKeyFor(path) {
    if (path === 'domain' || path === 'include_www') return 'domain';
    if (path === 'timezone' || path.startsWith('checks.')) return 'schedules';
    if (path.startsWith('notifications')) return 'notifications';
    return 'review';
  }

  function textInput(value, onInput, extra = {}) {
    return el('input', { type: 'text', value, autocomplete: 'off', spellcheck: 'false', onInput: ev => onInput(ev.target.value), ...extra });
  }

  function checkbox(checked, onChange, extra = {}) {
    return el('input', { type: 'checkbox', checked: checked || null, onChange: ev => onChange(ev.target.checked), ...extra });
  }

  function stepSummary(key) {
    const messages = stepErrors(key);
    if (!messages.length) return null;
    return el('section', { class: 'banner warn setup-step-errors', role: 'status', 'aria-labelledby': `setup-${key}-errors` },
      el('div', {},
        el('strong', { id: `setup-${key}-errors` }, `The last preview found ${messages.length} problem${messages.length === 1 ? '' : 's'} on this step`),
        el('ul', { class: 'issue-list' }, ...messages.map(m => el('li', {}, m))),
        outcomeIsCurrent() ? null : el('p', { class: 'muted' }, 'You have edited the draft since then; Review checks it again.')
      )
    );
  }

  function stepper() {
    return el('nav', { 'aria-label': 'Add domain steps' },
      el('ol', { class: 'setup-steps' }, ...STEPS.map((key, index) => {
        const count = key === 'review' ? 0 : stepErrors(key).length;
        return el('li', {},
          el('button', {
            type: 'button', class: 'link-button', 'aria-current': index === step ? 'step' : null,
            onClick: () => go(index)
          }, `${index + 1}. ${STEP_LABELS[key]}`, count ? el('span', { class: 'pill warning' }, `${count} issue${count === 1 ? '' : 's'}`) : null)
        );
      }))
    );
  }

  function domainStep() {
    return el('div', { class: 'card stack-tight' },
      field('Domain name', textInput(draft.domain, v => { draft.domain = v; }, { maxlength: '260', placeholder: 'example.com', inputmode: 'url' }),
        'domain', 'A registered .com name, without https://, www. or a path.'),
      el('label', { class: 'check-label' },
        checkbox(draft.include_www, v => { draft.include_www = v; }, { id: fieldId('include_www') }), ' Also check the www hostname')
    );
  }

  function scheduleRow(check) {
    const entry = draft.checks[check.name];
    const cron = textInput(entry.schedule, v => {
      entry.schedule = v;
      const match = PRESETS.find(([, value]) => value === v.trim());
      select.value = v.trim() === check.schedule ? 'default' : (match ? match[1] : 'custom');
    }, { maxlength: '100', 'aria-label': `${check.label} cron schedule`, disabled: !entry.enabled || null });
    const select = el('select', {
      'aria-label': `${check.label} frequency`, disabled: !entry.enabled || null,
      onChange: ev => {
        const value = ev.target.value;
        if (value === 'custom') { cron.focus(); return; }
        entry.schedule = value === 'default' ? check.schedule : value;
        cron.value = entry.schedule;
      }
    },
      el('option', { value: 'default' }, `InfraGuard default (${check.schedule})`),
      ...PRESETS.map(([label, value]) => el('option', { value }, label)),
      el('option', { value: 'custom' }, 'Custom cron')
    );
    const trimmed = entry.schedule.trim();
    select.value = trimmed === check.schedule ? 'default' : (PRESETS.some(([, v]) => v === trimmed) ? trimmed : 'custom');
    const toggle = checkbox(entry.enabled || check.required, v => {
      entry.enabled = v;            // the schedule text is kept while the check is off
      cron.disabled = select.disabled = !v;
    }, { disabled: check.required || null, 'aria-label': `Enable ${check.label}` });
    const messages = messagesFor(stepErrors('schedules'), `checks.${check.name}`);
    if (messages.length) cron.setAttribute('aria-invalid', 'true');
    const errorId = `${fieldId(`checks.${check.name}`)}-error`;
    if (messages.length) cron.setAttribute('aria-describedby', errorId);
    return el('div', { class: 'setup-check-row', role: 'group', 'aria-label': check.label },
      el('label', { class: 'check-label' }, toggle, ` ${check.label}`,
        check.required ? el('span', { class: 'subline' }, 'Always on: determines availability') : null),
      select,
      cron,
      messages.length ? el('ul', { id: errorId, class: 'field-error setup-row-error' }, ...messages.map(m => el('li', {}, m))) : null
    );
  }

  function schedulesStep() {
    return el('div', { class: 'stack-tight' },
      el('div', { class: 'card' },
        field('Timezone', textInput(draft.timezone, v => { draft.timezone = v; }, { maxlength: '64', placeholder: 'UTC' }),
          'timezone', 'Zone name such as UTC or Europe/London. Schedules run in this zone.')),
      el('div', { class: 'card' }, ...CHECKS.map(scheduleRow)),
      el('p', { class: 'muted' }, 'Five-field cron. The Master confirms each schedule and shows its next runs on Review.')
    );
  }

  function notificationsStep() {
    const n = draft.notifications;
    const telegram = el('div', { class: 'stack-tight', hidden: n.channel !== 'telegram' || null },
      field('Bot connection', textInput(n.connection, v => { n.connection = v; }, { maxlength: '32' }),
        'notifications.connection', 'Name of a bot connection configured on the Master (usually "default").'),
      field('Chat destination', textInput(n.destination, v => { n.destination = v; }, { maxlength: '24', inputmode: 'numeric', placeholder: '-1001234567890' }),
        'notifications.destination', 'Telegram chat ID. Bot tokens are never entered here.'),
      el('label', { class: 'check-label' }, checkbox(n.notify_on_recovery, v => { n.notify_on_recovery = v; }), ' Notify on recovery')
    );
    const channel = el('select', {
      onChange: ev => { n.channel = ev.target.value; telegram.hidden = n.channel !== 'telegram'; }
    }, el('option', { value: 'none' }, 'No bot'), el('option', { value: 'telegram' }, 'Telegram'));
    channel.value = n.channel;
    return el('div', { class: 'card stack-tight' },
      field('Bot integration', channel, 'notifications.channel', 'Monitoring works with or without notifications.'),
      telegram,
      el('p', { class: 'muted' }, 'The preview checks the shape only. It does not contact Telegram or send a test message.')
    );
  }

  function draftSummary() {
    const n = draft.notifications;
    return el('dl', { class: 'kv' },
      el('div', {}, el('dt', {}, 'Domain'), el('dd', {}, draft.domain.trim() ? `${draft.domain.trim()}${draft.include_www ? ' + www' : ''}` : '(not entered)')),
      el('div', {}, el('dt', {}, 'Timezone'), el('dd', {}, draft.timezone.trim() || '(not entered)')),
      el('div', {}, el('dt', {}, 'Notifications'), el('dd', {}, n.channel === 'telegram'
        ? `Telegram · ${n.destination.trim() || '(no chat ID)'} · recovery ${n.notify_on_recovery ? 'on' : 'off'}` : 'None'))
    );
  }

  function runsCell(name, result) {
    const configured = result.config && result.config.checks[name];
    const enabled = configured ? configured.enabled : (draft.checks[name].enabled || name === 'https');
    if (!enabled) return el('span', { class: 'muted' }, 'Disabled · no runs');
    const runs = result.runs[name];
    if (!runs) return el('span', { class: 'muted' }, 'Not previewed');
    if (!runs.length) return el('span', { class: 'muted' }, 'No run in the preview window');
    return el('ul', { class: 'setup-runs tabular' }, ...runs.map(r =>
      el('li', {}, r.local || r.slot, r.local ? el('span', { class: 'subline mono' }, r.slot) : null)));
  }

  function resultView(result) {
    const rows = CHECKS.map(c => {
      const configured = result.config && result.config.checks[c.name];
      const entry = draft.checks[c.name];
      const enabled = configured ? configured.enabled : (entry.enabled || c.required);
      return el('tr', { role: 'row' },
        el('td', { role: 'cell', 'data-label': 'Check' }, el('strong', {}, c.label), el('span', { class: 'subline mono' }, c.name)),
        el('td', { role: 'cell', 'data-label': 'Schedule', class: 'mono' }, enabled ? (configured ? configured.schedule : safeText(entry.schedule)) : 'Disabled'),
        el('td', { role: 'cell', 'data-label': 'Next runs' }, runsCell(c.name, result))
      );
    });
    const problems = STEPS.filter(key => result.errors[key].length);
    return el('div', { class: 'stack-tight' },
      result.valid
        ? el('div', { class: 'banner info', role: 'status' }, el('div', {}, el('strong', {}, 'The Master accepted this draft. '), 'Nothing has been saved or scheduled.'))
        : el('div', { class: 'banner warn', role: 'alert' }, el('div', {},
            el('strong', {}, 'The Master found problems in this draft. '), 'Nothing has been saved. Fix them on their steps and review again.')),
      problems.length ? el('div', { class: 'card' }, el('h2', {}, 'Problems by step'),
        ...problems.map(key => el('section', { class: 'setup-problem', 'aria-label': `${STEP_LABELS[key]} problems` },
          el('div', { class: 'heading' }, el('h3', {}, `${STEP_LABELS[key]} (${result.errors[key].length})`),
            key === 'review' ? null : el('button', { type: 'button', onClick: () => go(STEPS.indexOf(key)) }, `Edit ${STEP_LABELS[key].toLowerCase()}`)),
          el('ul', { class: 'issue-list' }, ...result.errors[key].map(m => el('li', {}, m)))
        ))) : null,
      result.target ? el('div', { class: 'card' }, el('h2', {}, 'Target'),
        el('dl', { class: 'kv' },
          el('div', {}, el('dt', {}, 'Primary URL'), el('dd', { class: 'mono' }, result.target.url)),
          el('div', {}, el('dt', {}, 'Hostnames'), el('dd', {}, result.target.hostnames.join(', '))),
          result.config ? el('div', {}, el('dt', {}, 'Timezone'), el('dd', {}, result.config.timezone)) : null,
          result.notifications ? el('div', {}, el('dt', {}, 'Notifications'), el('dd', {}, result.notifications.channel === 'telegram'
            ? `Telegram · ${result.notifications.destination} · recovery ${result.notifications.notify_on_recovery ? 'on' : 'off'}` : 'None')) : null
        )) : null,
      el('div', { class: 'card', style: 'padding:0;overflow:hidden' },
        el('div', { class: 'table-wrap' },
          el('table', { class: 'responsive-table', role: 'table', 'aria-label': 'Checks and next runs' },
            el('thead', { role: 'rowgroup' }, el('tr', { role: 'row' },
              el('th', { scope: 'col', role: 'columnheader' }, 'Check'),
              el('th', { scope: 'col', role: 'columnheader' }, 'Schedule'),
              el('th', { scope: 'col', role: 'columnheader' }, 'Next runs (local, then UTC)'))),
            el('tbody', { role: 'rowgroup' }, ...rows))))
    );
  }

  function failureView(o) {
    if (o.kind === 'network') {
      return el('div', { class: 'banner err', role: 'alert' }, el('div', {},
        el('strong', {}, 'The preview could not reach the Master panel. '),
        'Check your connection and try again. Your draft is kept.'));
    }
    if (o.kind === 'too_large') {
      return el('div', { class: 'banner err', role: 'alert' }, el('div', {},
        el('strong', {}, 'The draft is larger than 16 KiB and was not sent. '), 'Shorten the longest values and try again.'));
    }
    if (o.kind === 'invalid') {
      return el('div', { class: 'banner err', role: 'alert' }, el('div', {},
        el('strong', {}, `The panel received an answer it does not understand (HTTP ${o.status}). `), 'Your draft is kept; try again.'));
    }
    const hint = o.status === 403 ? 'The panel did not accept this request as coming from your signed-in panel page. Reload the panel and try again.'
      : o.status === 504 ? 'The Master did not finish the preview in time. It may be busy; try again shortly.'
      : o.status >= 500 ? 'The Master operator service is not available. Nothing was saved.'
      : 'The request was refused. Nothing was saved.';
    return el('div', { class: 'banner err', role: 'alert' }, el('div', {},
      el('div', { class: 'pill-row', style: 'margin-bottom:6px' }, pill(`HTTP ${o.status} · ${o.code}`, 'critical')),
      el('strong', {}, o.message), el('p', {}, hint), el('p', { class: 'muted' }, 'Your draft is kept.')));
  }

  // Why Save is not offered, when the review cannot base a save on the configuration.
  function saveUnavailableNote(base) {
    let text;
    if (!base || base.kind === 'network') text = 'Saving is unavailable: the panel could not read the saved domain configuration. Run the preview again.';
    else if (base.kind === 'state') text = 'Saving is not enabled on this Master. An administrator enables it in the panel configuration.';
    else if (base.code === 'fixture') text = base.message;
    else if (base.status === 404) text = 'Saving is not available from this page (read-only harness). Nothing can be saved here.';
    else text = `Saving is unavailable (HTTP ${base.status} · ${base.code}): ${base.message}`;
    return el('p', { class: 'muted setup-save-note' }, text);
  }

  function saveResultView(a) {
    const r = a.result;
    if (!r) return null;
    const retry = 'Retry save resends the same request, so the Master can never save it twice.';
    // Once a try was uncertain, a later refusal never proves that nothing was saved.
    const nothing = a.unresolved ? CHECK_DOMAINS : 'Nothing was saved.';
    let title; let detail; let cls = 'err';
    if (r.kind === 'network') {
      title = 'The panel did not receive an answer to the save.';
      detail = `It may or may not have been saved. ${retry}`;
    } else if (r.kind === 'invalid') {
      title = `The panel received a save answer it does not understand (HTTP ${r.status}).`;
      detail = `It may or may not have been saved. ${retry}`;
    } else if (r.status === 202) {
      cls = 'warn';
      title = 'The Master may have saved this domain but has not confirmed it yet.';
      detail = `${r.message} ${retry}`;
    } else if (r.code === 'busy') {
      cls = 'warn';
      title = 'Another save is in progress.';
      detail = `Try again in a moment. ${retry}`;
    } else if (r.code === 'stale_revision') {
      cls = 'warn';
      title = 'The domain configuration changed since this review.';
      detail = `This save was prepared at revision ${a.baseRevision}${r.currentRevision !== null ? `; it is now revision ${r.currentRevision}` : ''}. Review again before saving. ${nothing}`;
    } else if (r.code === 'domain_exists') {
      cls = 'warn';
      title = r.message;
      detail = 'If an earlier save of this draft went through, the domain is already listed on Domains. Nothing new was saved.';
    } else if (r.code === 'request_reused') {
      title = r.message;
      detail = `Review again to start a new save. ${nothing}`;
    } else if (r.status === 401) {
      title = 'Your panel session has ended.';
      detail = a.unresolved
        ? 'An earlier try of this save was not confirmed and may have saved the domain. Sign in again (reloading this page loses the draft), then check Domains for the earlier save before starting a new one.'
        : 'Sign in again. Reloading the panel loses this draft, so note its values first. Nothing was saved.';
    } else if (r.status === 403) {
      title = r.message;
      detail = r.code === 'saving_disabled' ? nothing
        : a.unresolved ? `Reloading the panel loses this draft and its request. ${nothing}`
          : 'Reload the panel and try again. Nothing was saved.';
    } else if (FINAL_STATUSES.includes(r.status)) {
      title = r.message;
      detail = `The request was refused. ${nothing}`;
    } else if (r.status === 503) {
      title = r.message;
      detail = `Retry when the Master is available. ${retry}`;
    } else {
      title = r.message;
      detail = `It may or may not have been saved. ${retry}`;
    }
    return el('div', { class: `banner ${cls}`, role: 'alert' }, el('div', {},
      r.status ? el('div', { class: 'pill-row', style: 'margin-bottom:6px' }, pill(`HTTP ${r.status} · ${r.code}`, cls === 'err' ? 'critical' : 'warning')) : null,
      el('strong', {}, title), el('p', {}, detail),
      r.code === 'domain_exists' || (a.unresolved && r.kind === 'refused')
        ? el('a', { class: 'btn', href: '#/domains?limit=100' }, 'Open Domains') : null));
  }

  function saveSection() {
    if (pending || !outcomeIsCurrent() || outcome.kind !== 'result') return null;
    if (!savingEnabled()) return saveUnavailableNote(outcome.base);
    const a = attemptForReview();
    if (!outcome.result.valid && !(a && a.result)) return null;
    const base = outcome.base.revision;
    const name = outcome.result.target ? outcome.result.target.hostnames[0] : draft.domain.trim();
    // An unresolved retry resends the body prepared at its original revision.
    const intro = a && a.unresolved
      ? `Retry save resends the save of ${name} prepared at revision ${a.baseRevision}, with the same request.${a.baseRevision !== base ? ` The configuration is now revision ${base}, possibly because that save went through.` : ''} If it was saved, the Master answers that it is already saved; it is never saved twice. `
      : `Save adds ${name} to the domain configuration reviewed at revision ${base} (it becomes revision ${base + 1}). `;
    const n = outcome.result.notifications;
    // A final refusal needs a new review (which clears it); an uncertain one is retried as is.
    const button = !canSave() ? null
      : a && a.final ? el('button', { type: 'button', class: 'primary', onClick: () => runPreview() }, 'Review again')
        : el('button', { type: 'button', class: 'primary', disabled: saving || null, onClick: runSave },
          saving ? 'Saving…' : (a && a.result ? 'Retry save' : 'Save domain'));
    return el('section', { class: 'card stack-tight setup-save', 'aria-labelledby': 'setup-save-title', 'aria-busy': saving ? 'true' : null },
      el('h2', { id: 'setup-save-title' }, 'Save'),
      el('p', {}, intro,
        'It changes no crontab and sends no notification. The domain shows as Awaiting first observation until a probe reports.'),
      n && n.channel === 'telegram' ? el('div', { class: 'banner warn', role: 'note' }, el('div', {},
        el('strong', {}, 'Telegram notifications cannot be saved yet. '),
        'The Master refuses this save rather than dropping the notification setting. Choose "No bot" to save without notifications.',
        el('p', {}, el('button', { type: 'button', onClick: () => go(STEPS.indexOf('notifications')) }, 'Edit notifications')))) : null,
      saving ? el('div', { class: 'banner info', role: 'status' }, 'Saving… Keep this page open; the answer can take up to 30 seconds.') : saveResultView(a || { result: null }),
      button ? el('div', { class: 'actions' }, button) : null
    );
  }

  function reviewStep() {
    const status = el('div', { class: 'setup-preview', 'aria-live': 'polite' });
    if (pending) {
      status.setAttribute('aria-busy', 'true');
      status.append(el('div', { class: 'banner info', role: 'status' }, 'Checking the draft with the Master… This can take up to 15 seconds.'));
    } else if (outcomeIsCurrent()) {
      status.append(outcome.kind === 'result' ? resultView(outcome.result) : failureView(outcome));
    }
    return el('div', { class: 'stack-tight' },
      el('div', { class: 'card' }, el('h2', {}, 'Draft sent for preview'), draftSummary()),
      status,
      saveSection(),
      el('p', { class: 'muted' }, 'The preview changes nothing on the Master. Save, when offered, only adds this domain to the configuration.')
    );
  }

  function focusRegion(selector) {
    const region = screen.querySelector(selector);
    if (region && (!document.activeElement || document.activeElement === document.body)) {
      region.tabIndex = -1;
      region.focus();
    }
  }

  async function runSave() {
    if (saving || !canSave()) return;
    let a = attemptForReview();
    if (a && a.final) return;          // settled: Review again first
    if (!a) {
      const requestId = newRequestId();
      a = attempt = {
        requestId, json: outcome.json, baseRevision: outcome.base.revision,
        body: saveBody(requestId, outcome.base.revision, outcome.json), result: null, final: false, unresolved: false
      };
    }
    saving = true;
    if (active) draw(false);
    announce('Saving the domain.');
    let result;
    try {
      result = await saveClient.save(a.body);
    } catch {
      result = { kind: 'network' };
    }
    saving = false;
    if (result.kind === 'saved' || result.kind === 'duplicate') {
      draft = null; outcome = null; attempt = null; step = 0;
      onSaved(result, active);
      return;
    }
    a.result = result;
    const refusal = result.kind === 'refused' && FINAL_STATUSES.includes(result.status);
    // A panel refusal of a retry (sign-in, origin, CSRF…) never reached the backend: the
    // earlier try stays unresolved and Retry stays, with the same request.
    a.final = refusal && (!a.unresolved || BACKEND_STATUSES.includes(result.status));
    if (!refusal) a.unresolved = true;
    if (result.kind === 'refused' && result.status === 422 && outcome && outcome.json === a.json && outcome.kind === 'result') {
      // Show the save's refusals on their steps, as a preview's would be.
      outcome = { ...outcome, result: { ...outcome.result, valid: false, errors: { ...result.errors } } };
    }
    if (!active || STEPS[step] !== 'review') { announce('The save did not complete. Open Add domain to see why.'); return; }
    draw(false);
    focusRegion('.setup-save');
    announce(a.unresolved && refusal ? `The save was refused. ${CHECK_DOMAINS}`
      : a.final ? 'The save was refused. Nothing was saved.' : 'The save is not confirmed. Retry save reuses the same request.');
  }

  async function runPreview() {
    if (saving) return;
    if (pending) pending.controller.abort();
    const json = draftJson(draft);
    const controller = new AbortController();
    const seq = ++requestSeq;
    pending = { controller, json };
    draw(false);
    announce('Checking the draft with the Master.');
    let result;
    let base;
    try {
      // The configuration revision this review is based on is read alongside it.
      [result, base] = await Promise.all([
        previewClient.preview(draft, controller.signal),
        saveClient.state(controller.signal)
      ]);
    } catch (err) {
      if (seq === requestSeq) pending = null;
      if (err && err.name === 'AbortError') return;
      result = { kind: 'network' };
      base = { kind: 'network' };
    }
    if (seq !== requestSeq) return;          // a newer preview or a step change won
    pending = null;
    outcome = { ...result, json, base };
    // A refused save is settled; an uncertain one is kept so a retry reuses its request.
    if (attempt && attempt.final) attempt = null;
    if (STEPS[step] !== 'review') return;
    draw(false);
    // The pressed button was replaced; keep keyboard focus on the new answer.
    focusRegion('.setup-preview');
    announce(result.kind === 'result'
      ? (result.result.valid
        ? `Preview finished: the draft is valid. Nothing was saved yet.${canSave() ? ' Save is available.' : ''}`
        : 'Preview finished with problems. Nothing was saved.')
      : 'The preview failed. Your draft is kept.');
  }

  function cancelPending() {
    if (pending) {
      pending.controller.abort();
      pending = null;
      requestSeq += 1;
    }
  }

  function go(index) {
    if (index === step || saving) return;
    if (STEPS[step] === 'review') cancelPending();
    step = index;
    draw(true);
    if (STEPS[step] === 'review' && !outcomeIsCurrent()) runPreview();
  }

  function draw(focus) {
    const key = STEPS[step];
    const body = key === 'domain' ? domainStep() : key === 'schedules' ? schedulesStep()
      : key === 'notifications' ? notificationsStep() : reviewStep();
    const actions = el('div', { class: 'actions setup-actions' },
      step > 0 ? el('button', { type: 'button', onClick: () => go(step - 1) }, 'Back') : null,
      key !== 'review'
        ? el('button', { type: 'submit', class: 'primary' }, step === STEPS.length - 2 ? 'Review' : 'Continue')
        : el('button', { type: 'button', disabled: pending || saving ? true : null, onClick: () => runPreview() },
            outcome ? 'Run preview again' : 'Run preview'),
      el('a', { class: 'btn', href: getLastDomainsHash() }, 'Back to Domains (keep draft)'),
      el('button', { type: 'button', class: 'danger-quiet', disabled: saving || null, onClick: discard }, 'Discard draft')
    );
    const form = el('form', { class: 'setup-form', novalidate: 'novalidate', onSubmit: ev => { ev.preventDefault(); go(step + 1); } },
      stepSummary(key), body, actions);
    screen.removeAttribute('aria-busy');
    screen.replaceChildren(
      el('p', {}, el('a', { class: 'link', href: getLastDomainsHash() }, '← Back to Domains')),
      el('div', { class: 'heading' },
        el('div', {}, el('h1', { id: 'page-title' }, key === 'review' ? 'Review draft' : 'Add a domain'),
          el('p', { class: 'muted mono' }, key === 'review' ? 'POST /api/v1/operator/domains/setup/preview · then optional Save' : `Step ${step + 1} of ${STEPS.length} · ${STEP_LABELS[key]}`)),
        previewClient.isFixtureMode ? pill('Fixture preview · synthetic answers', 'awaiting') : null),
      stepper(),
      form
    );
    if (focus) {
      const h1 = screen.querySelector('#page-title');
      h1.tabIndex = -1;
      h1.focus();
      announce(`Add domain, step ${step + 1} of ${STEPS.length}: ${STEP_LABELS[key]}.`);
    }
  }

  function discard() {
    if (saving) return;
    const uncertain = attempt && attempt.unresolved;
    if (!window.confirm(uncertain
      ? 'Discard this domain draft? An earlier save was not confirmed and may still have been saved; check Domains.'
      : 'Discard this domain draft? Nothing has been saved.')) return;
    cancelPending();
    draft = null;
    outcome = null;
    attempt = null;
    step = 0;
    window.location.hash = getLastDomainsHash();
  }

  // Route entry. The route's signal is aborted when the user navigates away; a
  // running preview is then cancelled, while the draft and last answer are kept.
  // A running save is never cancelled: its answer is still handled.
  function render(signal) {
    if (!draft) { draft = newDraft(); step = 0; outcome = null; attempt = null; }
    active = true;
    if (signal) {
      signal.addEventListener('abort', () => {
        active = false;
        if (STEPS[step] === 'review') cancelPending();
      }, { once: true });
    }
    draw(false);
    if (STEPS[step] === 'review' && !pending && !outcomeIsCurrent()) runPreview();
    return { focusTarget: 'heading' };
  }

  return { render, hasDraft };
}
