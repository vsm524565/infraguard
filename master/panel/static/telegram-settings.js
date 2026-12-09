// Telegram settings card for the Notifications view: write-only setup and rotation,
// enable/disable with a documented backlog confirmation, an explicit test queue and its
// redacted result. Backend contract: docs/architecture/operator-api.md ("Telegram settings").
//
// The bot token is typed into a password field, cleared from the field before the request is
// awaited, sent once, and never rendered, announced, stored or put in a URL. Every message is
// chosen from a code; no text from the server is shown.

import { createTelegramClient, TOKEN_RE, CHAT_RE, NAME_RE } from './telegram-client.js';

const POLL_MS = 5000;
const MAX_POLLS = 36;            // 3 minutes: a test expires after 10, the engine runs every 30 s

const FAILURE_TEXT = {
  unreachable: 'Telegram could not be reached',
  rate_limited: 'Telegram asked to slow down',
  server_error: 'Telegram had a server error',
  chat_migrated: 'the group became a supergroup with a new chat ID',
  bad_request: 'Telegram refused the chat ID',
  unauthorized: 'Telegram refused the bot token',
  forbidden: 'the bot cannot post to this chat',
  not_found: 'Telegram does not know this bot token',
  refused: 'Telegram refused the message',
  not_configured: 'no credentials were saved'
};

const REFUSAL_TEXT = {
  invalid_request: 'The values were not accepted. Check them and try again.',
  stale_revision: 'The credentials were changed elsewhere. The settings were reloaded; check them and try again.',
  not_configured: 'No Telegram credentials are saved yet.',
  test_pending: 'A test message is already waiting to be sent.',
  test_too_soon: 'A test was requested a moment ago.',
  state_unavailable: 'The Master cannot queue a test right now.',
  busy: 'The settings are being changed. Try again in a moment.',
  helper_unavailable: 'The Master settings helper cannot be reached.',
  config_unavailable: 'The alerting settings cannot be changed right now.',
  unsupported_media_type: 'The panel could not send this request.',
  unauthenticated: 'Your panel session ended. Sign in again to continue.',
  csrf_failed: 'The panel form token is not valid. Reload the page and try again.',
  forbidden: 'The panel rejected this request. Reload and sign in again if needed.',
  fixture: 'Telegram settings are not available in the fixture preview.'
};

const TEST_PILL = {
  queued: ['Queued', 'live'], sent: ['Sent', 'ok'], failed: ['Failed', 'critical'],
  expired: ['Expired', 'warning'], superseded: ['Superseded', 'warning']
};

const epochIso = seconds => {
  try { return new Date(seconds * 1000).toISOString().replace(/\.\d{3}Z$/, 'Z'); } catch { return null; }
};

export function createTelegramSettings({ el, pill, fmtTime, announce, fixture = false, client = null }) {
  const api = client || createTelegramClient({ fixture });
  const root = el('section', { class: 'card stack', id: 'telegram-settings', 'aria-labelledby': 'telegram-heading' });

  if (api.isFixtureMode) {
    root.append(
      el('h2', { id: 'telegram-heading' }, 'Telegram settings'),
      el('p', { class: 'muted' }, 'Telegram setup is available in the authenticated Master panel.')
    );
    return { element: root, mount() {}, destroy() {} };
  }

  let view = null;                 // { credentials, test } or { unavailable: code }
  let busy = false;
  let confirmCount = null;         // pending backlog confirmation: number of open problems
  let signal = null;
  let timer = null;
  let polls = 0;
  let destroyed = false;

  const feedback = el('p', { id: 'telegram-feedback', role: 'status', 'aria-live': 'polite', 'aria-atomic': 'true' });
  const statePill = el('span', {});
  const enabledPill = el('span', {});
  const maskedValue = el('dd', { class: 'mono' }, '—');
  const revisionValue = el('dd', { class: 'tabular' }, '—');
  const testValue = el('dd', {}, 'No test requested');

  const tokenInput = el('input', {
    id: 'telegram-token', type: 'password', autocomplete: 'off', autocapitalize: 'off',
    spellcheck: 'false', class: 'mono', maxlength: '80', 'aria-describedby': 'telegram-token-hint'
  });
  const chatInput = el('input', {
    id: 'telegram-chat', type: 'text', inputmode: 'numeric', autocomplete: 'off', class: 'mono',
    maxlength: '22', 'aria-describedby': 'telegram-chat-hint'
  });
  const nameInput = el('input', { id: 'telegram-name', type: 'text', autocomplete: 'off', maxlength: '64' });
  const saveButton = el('button', { type: 'submit', class: 'btn', id: 'telegram-save' }, 'Save credentials');
  const enableButton = el('button', { type: 'button', class: 'btn', id: 'telegram-enable' }, 'Enable');
  const testButton = el('button', { type: 'button', class: 'btn', id: 'telegram-test' }, 'Queue test message');
  const confirmText = el('p', { id: 'telegram-confirm-text' });
  const confirmHeading = el('h3', { id: 'telegram-confirm-heading', tabindex: '-1' }, 'Confirm enabling');
  const confirmYes = el('button', { type: 'button', class: 'btn', id: 'telegram-confirm-yes' }, 'Enable and announce');
  const confirmNo = el('button', { type: 'button', class: 'btn', id: 'telegram-confirm-no' }, 'Cancel');
  const confirmBox = el('div', { class: 'banner warn', id: 'telegram-confirm', role: 'group', hidden: '',
    'aria-labelledby': 'telegram-confirm-heading' }, el('div', {}, confirmHeading, confirmText,
    el('div', { class: 'actions' }, confirmYes, confirmNo)));

  const form = el('form', { id: 'telegram-form', class: 'stack', autocomplete: 'off', novalidate: '' },
    el('div', { class: 'field' },
      el('label', { for: 'telegram-token' }, 'Bot token'), tokenInput,
      el('span', { class: 'field-hint muted', id: 'telegram-token-hint' },
        'From @BotFather. Write-only: never shown again; enter it again to rotate it.')),
    el('div', { class: 'field' },
      el('label', { for: 'telegram-chat' }, 'Chat ID'), chatInput,
      el('span', { class: 'field-hint muted', id: 'telegram-chat-hint' }, 'A number. Groups have a negative chat ID.')),
    el('div', { class: 'field' },
      el('label', { for: 'telegram-name' }, 'Master name (optional)'), nameInput,
      el('span', { class: 'field-hint muted' }, 'Shown first in every notification. Leave empty to keep the current name.')),
    saveButton,
    el('p', { class: 'muted' }, 'Saving sends no message and does not change whether alerts are enabled.'));

  root.append(
    el('div', { class: 'heading' },
      el('h2', { id: 'telegram-heading' }, 'Telegram settings'),
      el('div', { class: 'pill-row' }, statePill, enabledPill)),
    el('dl', { class: 'kv tabular' },
      el('div', {}, el('dt', {}, 'Chat (masked)'), maskedValue),
      el('div', {}, el('dt', {}, 'Settings revision'), revisionValue),
      el('div', {}, el('dt', {}, 'Latest test'), testValue)),
    feedback, form,
    el('div', { class: 'stack' },
      el('h3', {}, 'Alerts and test'),
      el('p', { class: 'muted', id: 'telegram-enable-note' },
        'Enabling announces every open problem that was never sent (up to 20 individually, more as one summary). '
        + 'Test the credentials first.'),
      el('div', { class: 'actions' }, enableButton, testButton),
      el('p', { class: 'muted' }, 'A test is queued, then sent by the alert engine within about 30 seconds. It works while alerts are disabled.')),
    confirmBox);

  function say(message) {
    feedback.textContent = message;
    if (announce) announce(message);
  }

  function refusal(result) {
    if (result.kind === 'network') return 'The Master could not be reached. Nothing was changed that you can rely on; reload to check.';
    if (result.kind === 'invalid') return 'The panel answer was not understood. Reload to check the current settings.';
    if (result.code === 'test_too_soon' && result.retryAfter) return `${REFUSAL_TEXT.test_too_soon} Try again in ${result.retryAfter} seconds.`;
    return REFUSAL_TEXT[result.code] || `The request could not be completed (status ${result.status}).`;
  }

  function setBusy(value) {
    busy = value;
    root.toggleAttribute('aria-busy', value);
    refresh();
  }

  function refresh() {
    const credentials = view && view.credentials;
    const known = Boolean(credentials) && credentials.state !== 'unavailable' && credentials.revision !== null;
    const configured = known && credentials.state === 'configured';
    const enabled = known && credentials.enabled === true;
    const test = view && view.test;
    const testQueued = Boolean(test) && test.state === 'queued';

    statePill.replaceChildren(!view ? pill('Loading', 'unknown')
      : (view.unavailable || !known) ? pill('Unavailable', 'critical')
        : configured ? pill('Credentials saved', 'ok') : pill('Not configured', 'closed'));
    enabledPill.replaceChildren(known ? pill(enabled ? 'Alerts enabled' : 'Alerts disabled', enabled ? 'ok' : 'closed') : '');
    maskedValue.textContent = configured && credentials.masked ? credentials.masked : '—';
    revisionValue.textContent = known ? String(credentials.revision) : '—';
    paintTest(test);

    saveButton.textContent = configured ? 'Rotate credentials' : 'Save credentials';
    enableButton.textContent = enabled ? 'Disable alerts' : 'Enable alerts';
    saveButton.disabled = busy || !known;
    enableButton.disabled = busy || !configured || confirmCount !== null;
    testButton.disabled = busy || !configured || testQueued;
    for (const input of [tokenInput, chatInput, nameInput]) input.disabled = busy || !known;
    confirmYes.disabled = busy;
    confirmNo.disabled = busy;
    confirmBox.hidden = confirmCount === null;
  }

  function paintTest(test) {
    if (!test) {
      testValue.replaceChildren('No test requested');
      return;
    }
    const [label, cls] = TEST_PILL[test.state];
    const parts = [pill(label, cls), el('span', { class: 'mono' }, ` ${test.id.slice(0, 8)}`)];
    const requested = epochIso(test.requestedAt);
    if (requested) parts.push(el('span', { class: 'subline tabular' }, `Requested ${fmtTime(requested)} for settings revision ${test.revision}`));
    if (test.state === 'failed') {
      parts.push(el('span', { class: 'subline' }, `Failed: ${FAILURE_TEXT[test.code] || 'delivery failed'}${test.code ? ` (${test.code})` : ''}.`));
    } else if (test.state === 'superseded') {
      parts.push(el('span', { class: 'subline' }, 'The credentials changed before this test was sent, so nothing was sent. Queue a new test.'));
    } else if (test.state === 'expired') {
      parts.push(el('span', { class: 'subline' }, 'It was not sent within 10 minutes. Queue a new test.'));
    } else if (test.state === 'sent') {
      parts.push(el('span', { class: 'subline' }, 'Telegram accepted the message. Check that it arrived in the chat.'));
    } else {
      parts.push(el('span', { class: 'subline' }, 'Waiting for the alert engine (within about 30 seconds).'));
    }
    testValue.replaceChildren(...parts);
  }

  function stopPolling() {
    if (timer !== null) clearTimeout(timer);
    timer = null;
  }

  function schedulePoll() {
    stopPolling();
    if (destroyed || !view || !view.test || view.test.state !== 'queued') return;
    if (polls >= MAX_POLLS) {
      say('The test result is not available yet. Reload the page to check it later.');
      return;
    }
    timer = setTimeout(async () => {
      timer = null;
      polls += 1;
      await load(false);
    }, POLL_MS);
  }

  async function load(resetPolls = true) {
    if (resetPolls) polls = 0;
    let result;
    try {
      result = await api.read(signal);
    } catch {
      return;                                           // aborted: the view is being replaced
    }
    if (destroyed || (signal && signal.aborted)) return;
    const before = view && view.test;
    view = result.kind === 'state' ? { credentials: result.credentials, test: result.test } : { unavailable: result.code };
    if (view.unavailable) say('Telegram settings could not be read. Nothing is shown as saved or enabled.');
    refresh();
    const after = view.test;
    if (before && before.state === 'queued' && after && after.id === before.id && after.state !== 'queued') {
      say(`Test ${after.state}.`);
    }
    schedulePoll();
  }

  async function act(action, body) {
    setBusy(true);
    let result;
    try {
      result = await api.post(action, body);
    } finally {
      setBusy(false);
    }
    return result;
  }

  form.addEventListener('submit', async event => {
    event.preventDefault();
    if (busy || !view || !view.credentials || view.credentials.revision === null) return;
    const token = tokenInput.value.trim();
    const chat = chatInput.value.trim();
    const name = nameInput.value.trim();
    // Messages name the field only, never a value.
    if (!TOKEN_RE.test(token)) return say('The bot token does not look like a bot token (digits, a colon, then about 35 characters). Enter it again.');
    if (!CHAT_RE.test(chat)) return say('The chat ID must be a number.');
    if (name && !NAME_RE.test(name)) return say('The Master name must be 1-64 printable characters without quotes.');
    let body = JSON.stringify({ revision: view.credentials.revision, bot_token: token, chat_id: chat, ...(name ? { master_name: name } : {}) });
    tokenInput.value = '';                              // write-only: gone before the request is awaited
    say('Saving credentials…');
    const result = await act('credentials', body);
    body = '';
    if (result.kind === 'ok') {
      chatInput.value = '';
      nameInput.value = '';
      say(`Credentials saved (settings revision ${result.credentials.revision}). No message was sent`
        + `${result.credentials.enabled ? '; alerts stay enabled' : ' and alerts stay disabled'}.`
        + `${result.audit === 'incomplete' ? ' The audit record is incomplete.' : ''}`);
      await load();
      return;
    }
    say(`Nothing was saved that you can rely on. ${refusal(result)} Enter the token again.`);
    if (result.kind === 'refused' && result.code === 'stale_revision') await load();
  });

  async function enable(acknowledge) {
    const credentials = view && view.credentials;
    if (busy || !credentials || credentials.revision === null) return;
    const turningOn = credentials.enabled !== true;
    const body = JSON.stringify({ revision: credentials.revision, enabled: turningOn, ...(turningOn && acknowledge ? { acknowledge_backlog: true } : {}) });
    say(turningOn ? 'Enabling alerts…' : 'Disabling alerts…');
    const result = await act('enabled', body);
    if (result.kind === 'ok') {
      confirmCount = null;
      say(result.credentials.enabled ? 'Alerts enabled.' : 'Alerts disabled.');
      await load();
      enableButton.focus();
      return;
    }
    if (result.kind === 'refused' && result.code === 'backlog_unacknowledged' && result.backlog) {
      confirmCount = result.backlog;
      const noun = confirmCount === 1 ? 'open problem was' : 'open problems were';
      confirmText.textContent = `${confirmCount} ${noun} never sent. Enabling alerts announces `
        + `${confirmCount > 20 ? 'them as one summary and the first notices individually' : 'each one'} in the chat now. `
        + 'This cannot be undone.';
      refresh();
      confirmHeading.focus();
      say('Confirm enabling: open problems that were never sent will be announced.');
      return;
    }
    say(refusal(result));
    if (result.kind === 'refused' && result.code === 'stale_revision') await load();
  }

  enableButton.addEventListener('click', () => void enable(false));
  confirmYes.addEventListener('click', () => void enable(true));
  confirmNo.addEventListener('click', () => {
    confirmCount = null;
    refresh();
    say('Enabling cancelled. Nothing was sent.');
    enableButton.focus();
  });

  testButton.addEventListener('click', async () => {
    const credentials = view && view.credentials;
    if (busy || !credentials || credentials.revision === null) return;
    say('Queueing test message…');
    const result = await act('test', JSON.stringify({ revision: credentials.revision }));
    if (result.kind === 'queued') {
      view = { credentials, test: { ...result.test } };
      say('Test queued. The alert engine sends it within about 30 seconds.');
      refresh();
      polls = 0;
      schedulePoll();
      return;
    }
    say(refusal(result));
    if (result.kind === 'refused' && ['stale_revision', 'test_pending'].includes(result.code)) await load();
  });

  function destroy() {
    destroyed = true;
    stopPolling();
    tokenInput.value = '';
    confirmCount = null;
  }

  return {
    element: root,
    // Called on every render of the Notifications view; the form is kept across repaints.
    mount(abortSignal) {
      destroyed = false;
      signal = abortSignal || null;
      confirmCount = null;
      tokenInput.value = '';
      view = null;
      refresh();
      if (signal) signal.addEventListener('abort', destroy, { once: true });
      void load();
    },
    destroy
  };
}
