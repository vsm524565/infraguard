// Import domains from an inventory (aaPanel pilot): paste the inventory, preview, select, add.
// Backend contract: docs/architecture/domain-import.md. Nothing here discovers anything; the
// preview reads the saved configuration only, and adding sends no notification and changes no
// schedule. Messages are chosen from codes; the only server text shown is the wizard's own
// per-item reasons, as plain text.

import { newRequestId, previewBody, addBody, MAX_INVENTORY_BYTES, MAX_SELECTED } from './domain-import-client.js';

const REFUSAL_TEXT = {
  invalid_inventory: 'The inventory is not in the documented format. Nothing was added.',
  invalid_selection: 'The selection is not valid. Select domains from the preview.',
  invalid_request: 'The request was not accepted. Preview again.',
  request_reused: 'This request was already used for a different selection. Preview and try again.',
  config_unreadable: 'The saved domain configuration cannot be read. Nothing was added.',
  saving_disabled: 'Saving is not enabled on this Master.',
  busy: 'Another save is in progress. Try again in a moment.',
  state_unavailable: 'The Master cannot save right now. Nothing was added.',
  audit_unavailable: 'The Master cannot record the change right now. Nothing was added.',
  config_too_large: 'The configuration would become too large. Nothing was added.',
  import_failed: 'The import did not finish. Retry; the Master resolves it safely.',
  unauthenticated: 'Your panel session ended. Sign in again to continue.',
  csrf_failed: 'The panel form token is not valid. Reload the page and try again.',
  forbidden: 'The panel rejected this request. Reload and sign in again if needed.',
  fixture: 'Importing is not available in the fixture preview.'
};
const STATUS_LABEL = { new: ['New', 'live'], already_present: ['Already monitored', 'ok'], invalid: ['Not accepted', 'warning'], added: ['Added', 'ok'] };

export function createDomainImportController({ importClient, el, pill, announce, screen, getLastDomainsHash }) {
  let text = '';
  let inventory = null;          // the parsed inventory last previewed
  let preview = null;            // { items, counts, ignored, revision }
  let selected = new Set();
  let attempt = null;            // { body, requestId, unresolved } for the current selection
  let feedback = null;           // { tone, message }
  let busy = false;
  let active = false;

  const say = (tone, message) => { feedback = { tone, message }; announce(message); };

  function parseInput() {
    if (new TextEncoder().encode(text).length > MAX_INVENTORY_BYTES) return { error: 'The inventory is larger than 64 KiB.' };
    try {
      const parsed = JSON.parse(text);
      if (!parsed || typeof parsed !== 'object' || Array.isArray(parsed)) return { error: 'The inventory must be one JSON object.' };
      return { value: parsed };
    } catch { return { error: 'The text is not valid JSON.' }; }
  }

  async function runPreview({ keepFeedback = false } = {}) {
    const parsed = parseInput();
    if (parsed.error) { preview = null; say('err', parsed.error); draw(); return; }
    busy = true; if (!keepFeedback) feedback = null; draw();
    let result;
    try { result = await importClient.preview(previewBody(parsed.value)); } catch { result = { kind: 'network' }; }
    busy = false;
    if (result.kind === 'preview') {
      inventory = parsed.value; preview = result; attempt = null;
      selected = new Set(result.items.filter(i => i.status === 'new').slice(0, MAX_SELECTED).map(i => i.domain));
      if (!keepFeedback) say('info', `Preview finished: ${result.counts.new} new, ${result.counts.already_present} already monitored, ${result.counts.invalid} not accepted. Nothing was added.`);
    } else {
      preview = null;
      say('err', result.kind === 'refused' ? (REFUSAL_TEXT[result.code] || 'The preview was refused. Nothing was added.')
        : result.kind === 'network' ? 'The panel could not be reached. Nothing was added.' : 'The panel answer was not understood.');
    }
    if (active) draw();
  }

  async function runAdd() {
    if (busy || !preview || selected.size === 0) return;
    const names = preview.items.filter(i => i.status === 'new' && selected.has(i.domain)).map(i => i.domain);
    // The same selection resends the same body (and request ID); a changed one starts a new request.
    const key = names.join(',');
    if (!attempt || attempt.names !== key) {
      const requestId = newRequestId();
      attempt = { names: key, requestId, body: addBody(requestId, inventory, names), unresolved: false };
    }
    busy = true; draw();
    let result;
    try { result = await importClient.add(attempt.body); } catch { result = { kind: 'network' }; }
    busy = false;
    if (result.kind === 'added') {
      const added = result.items.filter(i => i.status === 'added').length;
      attempt = null;
      await runPreview({ keepFeedback: true });
      say('info', result.outcome === 'unchanged' ? 'Nothing was added: every selected domain was already monitored or not accepted.'
        : result.outcome === 'duplicate' ? 'This request was already applied. Nothing more was added.'
          : `${added} ${added === 1 ? 'domain' : 'domains'} added (configuration revision ${result.revision}). It is listed as Awaiting first observation until a probe reports. No crontab was changed and no notification was sent.`);
    } else {
      attempt.unresolved = result.kind === 'network' || result.kind === 'invalid';
      say('err', result.kind === 'refused' ? (REFUSAL_TEXT[result.code] || 'The import was refused. Nothing was added.')
        : 'The result is not confirmed. Retry reuses the same request, so nothing is added twice.');
    }
    if (active) draw();
  }

  function itemRow(item) {
    const [label, cls] = STATUS_LABEL[item.status];
    const selectable = item.status === 'new';
    const box = el('input', {
      type: 'checkbox', id: `import-${item.domain}`, checked: selected.has(item.domain) || null,
      disabled: !selectable || busy || null, 'aria-label': `Add ${item.domain}`,
      onChange: ev => { if (ev.target.checked) selected.add(item.domain); else selected.delete(item.domain); draw(); }
    });
    return el('tr', { role: 'row' },
      el('td', { role: 'cell', 'data-label': 'Select' }, selectable ? box : null),
      el('td', { role: 'cell', 'data-label': 'Domain' }, el('strong', {}, item.domain || '(not in the inventory)'),
        item.includeWww ? el('span', { class: 'subline' }, 'Also checks www') : null),
      el('td', { role: 'cell', 'data-label': 'Status' }, pill(label, cls),
        ...item.errors.map(e => el('span', { class: 'subline' }, e))));
  }

  function draw() {
    const tooMany = selected.size > MAX_SELECTED;
    const controls = el('form', { class: 'setup-form', novalidate: 'novalidate', onSubmit: ev => { ev.preventDefault(); runPreview(); } },
      el('div', { class: 'field' },
        el('label', { for: 'import-inventory' }, 'Inventory (JSON)'),
        el('textarea', {
          id: 'import-inventory', rows: '8', spellcheck: 'false', autocomplete: 'off', class: 'mono',
          'aria-describedby': 'import-hint', onInput: ev => { text = ev.target.value; }
        }, text),
        el('p', { class: 'muted', id: 'import-hint' }, 'An infraguard.domain-inventory document for an aaPanel server: site names and aliases only. Nothing is looked up, and no credentials belong here. Up to 64 KiB.')),
      el('div', { class: 'actions' },
        el('button', { type: 'submit', class: 'primary', id: 'import-preview', disabled: busy || null }, preview ? 'Preview again' : 'Preview')));
    const table = preview && preview.items.length ? el('div', { class: 'table-wrap' },
      el('table', { role: 'table', 'aria-label': 'Inventory preview' },
        el('thead', {}, el('tr', {}, el('th', {}, 'Select'), el('th', {}, 'Domain'), el('th', {}, 'Status'))),
        el('tbody', {}, ...preview.items.map(itemRow)))) : null;
    const add = preview ? el('div', { class: 'actions' },
      el('button', { type: 'button', class: 'primary', id: 'import-add', disabled: busy || selected.size === 0 || tooMany || null, onClick: runAdd },
        attempt && attempt.unresolved ? 'Retry add' : `Add ${selected.size} selected`),
      el('p', { class: 'muted' }, `Only new, accepted domains can be selected (at most ${MAX_SELECTED}). Adding uses the default checks and sends no notification.`)) : null;
    screen.removeAttribute('aria-busy');
    screen.replaceChildren(
      el('p', {}, el('a', { class: 'link', href: getLastDomainsHash() }, '← Back to Domains')),
      el('div', { class: 'heading' }, el('div', {}, el('h1', { id: 'page-title' }, 'Import domains'),
        el('p', { class: 'muted mono' }, 'POST /api/v1/panel/domains/import/preview · then optional add'))),
      importClient.isFixtureMode ? el('p', { class: 'banner info' }, 'Importing is available in the authenticated Master panel.') : controls,
      el('p', { id: 'import-feedback', role: 'status', 'aria-live': 'polite', class: feedback ? `banner ${feedback.tone}` : '' }, feedback ? feedback.message : ''),
      preview && preview.ignored ? el('p', { class: 'muted' }, `${preview.ignored} name(s) that are not plain host names were ignored.`) : null,
      table, add);
  }

  function render(signal) {
    active = true;
    if (signal) signal.addEventListener('abort', () => { active = false; }, { once: true });
    draw();
    return { focusTarget: 'heading' };
  }

  return { render, hasDraft: () => text.length > 0 };
}
