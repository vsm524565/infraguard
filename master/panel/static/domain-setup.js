// Add domain wizard: Domain → Check schedules → Notifications → Review (preview only).
// The draft lives in memory for the page's lifetime, so leaving the wizard, a failed
// preview or an error never loses edits. Nothing here saves configuration, changes a
// crontab or sends a notification; the Review step only asks the Master to check.

import { CHECKS, PRESETS, STEPS, STEP_LABELS, draftJson, newDraft, safeText } from './domain-setup-client.js';

// Field paths as the preview names them in its messages ("checks.tls.schedule: ...").
function messagesFor(errors, path) {
  if (!errors) return [];
  return errors.filter(m => m.startsWith(`${path}:`) || m.startsWith(`${path}.`));
}

export function createDomainSetupController({ previewClient, el, pill, announce, screen, getLastDomainsHash }) {
  let draft = null;
  let step = 0;
  let outcome = null;          // last preview outcome, with the draft JSON it answered
  let pending = null;          // { controller, json } while a preview runs
  let requestSeq = 0;

  const hasDraft = () => draft !== null;
  const stepErrors = key => (outcome && outcome.kind === 'result' ? outcome.result.errors[key] : []);
  const outcomeIsCurrent = () => outcome !== null && draft !== null && outcome.json === draftJson(draft);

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
      el('p', { class: 'muted' }, 'Preview only. Saving, scheduling and notifications are not available in this panel yet; this check changes nothing on the Master.')
    );
  }

  async function runPreview() {
    if (pending) pending.controller.abort();
    const json = draftJson(draft);
    const controller = new AbortController();
    const seq = ++requestSeq;
    pending = { controller, json };
    draw(false);
    announce('Checking the draft with the Master.');
    let result;
    try {
      result = await previewClient.preview(draft, controller.signal);
    } catch (err) {
      if (seq === requestSeq) pending = null;
      if (err && err.name === 'AbortError') return;
      result = { kind: 'network' };
    }
    if (seq !== requestSeq) return;          // a newer preview or a step change won
    pending = null;
    outcome = { ...result, json };
    if (STEPS[step] !== 'review') return;
    draw(false);
    // The pressed button was replaced; keep keyboard focus on the new answer.
    const region = screen.querySelector('.setup-preview');
    if (region && (!document.activeElement || document.activeElement === document.body)) {
      region.tabIndex = -1;
      region.focus();
    }
    announce(result.kind === 'result'
      ? (result.result.valid ? 'Preview finished: the draft is valid. Nothing was saved.' : 'Preview finished with problems. Nothing was saved.')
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
    if (index === step) return;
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
        : el('button', { type: 'button', class: 'primary', disabled: pending ? true : null, onClick: () => runPreview() },
            outcome ? 'Run preview again' : 'Run preview'),
      el('a', { class: 'btn', href: getLastDomainsHash() }, 'Back to Domains (keep draft)'),
      el('button', { type: 'button', class: 'danger-quiet', onClick: discard }, 'Discard draft')
    );
    const form = el('form', { class: 'setup-form', novalidate: 'novalidate', onSubmit: ev => { ev.preventDefault(); go(step + 1); } },
      stepSummary(key), body, actions);
    screen.removeAttribute('aria-busy');
    screen.replaceChildren(
      el('p', {}, el('a', { class: 'link', href: getLastDomainsHash() }, '← Back to Domains')),
      el('div', { class: 'heading' },
        el('div', {}, el('h1', { id: 'page-title' }, key === 'review' ? 'Review draft' : 'Add a domain'),
          el('p', { class: 'muted mono' }, key === 'review' ? 'POST /api/v1/operator/domains/setup/preview · saves nothing' : `Step ${step + 1} of ${STEPS.length} · ${STEP_LABELS[key]}`)),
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
    if (!window.confirm('Discard this domain draft? Nothing has been saved.')) return;
    cancelPending();
    draft = null;
    outcome = null;
    step = 0;
    window.location.hash = getLastDomainsHash();
  }

  // Route entry. The route's signal is aborted when the user navigates away; a
  // running preview is then cancelled, while the draft and last answer are kept.
  function render(signal) {
    if (!draft) { draft = newDraft(); step = 0; outcome = null; }
    if (signal) signal.addEventListener('abort', () => { if (STEPS[step] === 'review') cancelPending(); }, { once: true });
    draw(false);
    if (STEPS[step] === 'review' && !pending && !outcomeIsCurrent()) runPreview();
    return { focusTarget: 'heading' };
  }

  return { render, hasDraft };
}
