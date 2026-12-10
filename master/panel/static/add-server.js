import { csrfHeaders } from './domain-setup-client.js';
import { createServerReview } from './server-analysis.js';

const SESSIONS = '/api/v1/operator/onboarding/sessions';
const TERMINAL = new Set(['reporting', 'expired', 'cancelled', 'replaced', 'failed']);
const LABELS = {
  issued: 'Waiting for the server',
  claimed: 'Token claimed',
  enrolled: 'Enrolled · waiting for the first heartbeat',
  reporting: 'Reporting · first heartbeat accepted',
  expired: 'Session expired',
  cancelled: 'Session cancelled',
  replaced: 'Session replaced',
  failed: 'Enrollment failed'
};
const ERRORS = {
  session_active: 'Another enrollment session is active.',
  session_claimed: 'A server has claimed this session. It cannot be replaced or cancelled.',
  onboarding_not_configured: 'The Master has not been configured for onboarding.',
  too_many_sessions: 'The Master has reached its enrollment session limit. Try again later.',
  unauthenticated: 'Your panel session ended. Sign in again to continue.',
  forbidden: 'The panel rejected this request. Reload and sign in again if needed.',
  unknown_session: 'The Master no longer has this session.'
};
const OS = {
  ubuntu: 'Ubuntu',
  debian: 'Debian',
  almalinux: 'AlmaLinux'
};

export function isOnboardingSessionId(id) {
  return typeof id === 'string' && /^[0-9a-f]{8}-[0-9a-f]{4}-4[0-9a-f]{3}-[89ab][0-9a-f]{3}-[0-9a-f]{12}$/.test(id);
}

async function exchange(path, signal, payload) {
  const post = payload !== undefined;
  try {
    const response = await fetch(path, {
      method: post ? 'POST' : 'GET', signal,
      mode: 'same-origin', credentials: 'same-origin', cache: 'no-store', redirect: 'error',
      headers: { Accept: 'application/json', ...(post ? { 'Content-Type': 'application/json', ...csrfHeaders() } : {}) },
      ...(post ? { body: JSON.stringify(payload) } : {})
    });
    return { status: response.status, body: await response.json() };
  } catch {
    return { status: 0, body: null };
  }
}

export function createAddServerController({ el, screen, getLastServersHash, fixture, pill = (label) => el('span', {}, label), announce = () => {} }) {
  function render(sessionId, signal) {
    screen.removeAttribute('aria-busy');
    const title = el('h1', { id: 'page-title' }, 'Add Server');
    const setup = el('section', { class: 'card stack' });
    const progress = el('section', { class: 'card stack', hidden: true });
    const status = el('p', { role: 'status', 'aria-live': 'polite', 'aria-atomic': 'true' });
    const details = el('div', { class: 'stack' });
    const actionFeedback = el('p', { class: 'muted onboarding-feedback', role: 'status', 'aria-live': 'polite', 'aria-atomic': 'true' });
    const tokenBox = el('div', { class: 'stack', hidden: true });
    progress.append(el('h2', { tabindex: '-1' }, 'Enrollment progress'), status, tokenBox, details, actionFeedback);
    screen.replaceChildren(
      el('div', { class: 'heading' }, title, el('a', { class: 'btn', href: getLastServersHash() }, 'Back to Servers')),
      setup, progress
    );
    if (fixture) {
      setup.append(el('p', {}, 'Enrollment is available in the authenticated Master panel.'));
      return;
    }

    let last = null;
    let timer;
    let reading = false;
    let readVersion = 0;
    let writing = false;
    let token = '';
    let routeHash = window.location.hash;
    const current = () => !signal.aborted && window.location.hash === routeHash;
    const readPath = () => `${SESSIONS}/${sessionId}`;
    const setStatus = value => { if (value !== status.textContent) status.textContent = value; };

    function clearToken() {
      token = '';
      const input = tokenBox.querySelector('input');
      if (input) input.value = '';
      tokenBox.replaceChildren();
      tokenBox.hidden = true;
    }
    signal.addEventListener('abort', () => {
      clearTimeout(timer);
      clearToken();
    }, { once: true });

    function reportAction(message) {
      actionFeedback.textContent = message;
    }

    async function copy(value, label) {
      reportAction('');
      try {
        await navigator.clipboard.writeText(value);
        if (current()) reportAction(`${label} copied.`);
      } catch {
        if (current()) reportAction(`Could not copy ${label.toLowerCase()}. Select and copy it manually.`);
      }
    }

    function showToken() {
      const input = el('input', {
        id: 'enrollment-token', type: 'text', readonly: '', autocomplete: 'off', class: 'mono',
        autocapitalize: 'off', spellcheck: 'false'
      });
      input.value = token;
      tokenBox.hidden = false;
      tokenBox.append(
        el('label', { for: 'enrollment-token' }, 'Enrollment token'),
        input,
        el('p', {}, 'Copy this token now. The panel only shows it once. Enter it when the installer prompts on the server.'),
        el('button', { class: 'btn', type: 'button', onClick: () => { if (token) void copy(token, 'Token'); } }, 'Copy token')
      );
    }

    function present(snapshot, error = '') {
      progress.hidden = false;
      setup.hidden = true;
      tokenBox.hidden = !token || Boolean(error);
      if (error) {
        setStatus(`Current status unknown. ${error}${snapshot ? ` Last confirmed: ${LABELS[snapshot.state]}.` : ''}`);
      } else {
        setStatus(LABELS[snapshot.state]);
      }
      const rows = [];
      if (snapshot) {
        const notes = [
          snapshot.os && ['Operating system', OS[snapshot.os]],
          Number.isFinite(snapshot.expires_at) && ['Token expires', new Date(snapshot.expires_at * 1000).toLocaleString()],
          snapshot.liveness && ['Liveness at last check', snapshot.liveness.replaceAll('_', ' ')],
          snapshot.first_heartbeat_at && ['First accepted heartbeat', snapshot.first_heartbeat_at],
          snapshot.claim && ['Agent ID', snapshot.claim.agent_id],
          snapshot.claim && ['Reported hostname', snapshot.claim.hostname],
          snapshot.claim && ['Public key fingerprint', snapshot.claim.key_fingerprint],
          snapshot.failure && ['Failure reason', snapshot.failure.code.replaceAll('_', ' ')]
        ].filter(Boolean);
        rows.push(el('dl', { class: 'onboarding-details' }, notes.flatMap(([label, value]) => [
          el('dt', {}, label), el('dd', {}, value)
        ])));
        if (snapshot.claim) rows.push(el('p', {},
          'Compare the Agent ID, reported hostname and key fingerprint with the installer output on the intended server. The hostname is self-reported.'));
        if (snapshot.install && typeof snapshot.install.command === 'string') {
          const command = snapshot.install.command;
          const commandText = el('pre', { id: 'onboarding-command', tabindex: '0', class: 'onboarding-command' },
            el('code', {}, command));
          if (error || TERMINAL.has(snapshot.state)) {
            rows.push(el('details', {}, el('summary', {}, 'Previous installation command'), commandText));
          } else {
            rows.push(
              el('h3', { id: 'onboarding-command-label' }, 'Installation command'),
              el('p', {}, 'Run this command on the server you are adding.'),
              Array.isArray(snapshot.install.side_effects) && el('ul', {},
                snapshot.install.side_effects.map(note => el('li', {}, note))),
              commandText,
              el('button', { type: 'button', class: 'btn', onClick: () => void copy(command, 'Command') }, 'Copy command')
            );
          }
        }
        if (snapshot.state === 'issued' && !error) {
          rows.push(el('p', {}, 'Installation progress is not visible here until the server contacts the Master.'),
            el('button', { type: 'button', class: 'btn', onClick: () => void cancel() }, 'Cancel session'));
        }
        if (snapshot.state === 'reporting' && isOnboardingSessionId(snapshot.claim?.agent_id)) {
          rows.push(el('a', { class: 'btn', href: `#/servers/${snapshot.claim.agent_id}` }, 'View server'));
        }
      }
      if (error && !snapshot) rows.push(el('a', { href: '#/servers/add', class: 'btn' }, 'Start a session'));
      if (snapshot && TERMINAL.has(snapshot.state)) rows.push(el('a', { href: '#/servers/add', class: 'btn' }, 'Start another session'));
      const hadFocus = details.contains(document.activeElement);
      details.replaceChildren(...rows);
      if (hadFocus) progress.querySelector('h2').focus();
    }

    function schedule() {
      clearTimeout(timer);
      if (current() && (!last || !TERMINAL.has(last.state))) timer = setTimeout(read, 5000);
    }

    async function read() {
      if (!current() || writing || reading) return;
      reading = true;
      const version = ++readVersion;
      const result = await exchange(readPath(), signal);
      if (version !== readVersion) return;
      reading = false;
      if (!current() || writing) return;
      const data = result.body;
      if (result.status === 200 && data?.api_version === '1' && data.session_id === sessionId && Object.hasOwn(LABELS, data.state)) {
        // Preserve focused controls and text selection when the server reports no change.
        const changed = JSON.stringify(last) !== JSON.stringify(data) || details.dataset.unknown === 'true';
        last = data;
        if (TERMINAL.has(last.state)) clearToken();
        if (changed) present(last);
        delete details.dataset.unknown;
      } else {
        const message = ERRORS[data?.error?.code] ?? 'Could not check enrollment progress.';
        if (details.dataset.unknown !== 'true' || !status.textContent.includes(message)) present(last, message);
        details.dataset.unknown = 'true';
        if (result.status === 404 || result.status === 401 || result.status === 403) {
          clearToken();
          return;
        }
      }
      schedule();
    }

    async function cancel() {
      if (writing || !window.confirm('Cancel this enrollment session? Its token will stop working.')) return;
      writing = true;
      reportAction('Cancelling session…');
      clearTimeout(timer);
      readVersion += 1;
      reading = false;
      const result = await exchange(`${readPath()}/cancel`, signal, {});
      writing = false;
      if (!current()) return;
      if (result.status === 200 && result.body?.session_id === sessionId && TERMINAL.has(result.body.state)) {
        clearToken();
        last = { ...last, state: result.body.state };
        present(last);
        reportAction('Cancellation request completed.');
        progress.querySelector('h2').focus();
      } else {
        reportAction(ERRORS[result.body?.error?.code] ?? 'Could not confirm cancellation. Checking the session again.');
        await read();
      }
    }

    if (sessionId) {
      setup.hidden = true;
      progress.hidden = false;
      setStatus('Checking enrollment progress…');
      void read();
      return;
    }

    const form = el('form', { class: 'stack' });
    const os = el('select', { id: 'enrollment-os', required: true },
      el('option', { value: '', selected: true, disabled: true }, 'Select an operating system'),
      Object.entries(OS).map(([value, label]) => el('option', { value }, label)));
    const time = el('select', { id: 'enrollment-time' },
      el('option', { value: 'chrony' }, 'Install and configure chrony'),
      el('option', { value: 'existing' }, 'Keep existing time synchronization'));
    const note = el('p', { class: 'muted' });
    const feedback = el('p', { role: 'status', 'aria-live': 'polite' });
    const actions = el('div', { class: 'inline-actions' });
    const submit = el('button', { type: 'submit', class: 'btn' }, 'Create enrollment session');

    function notes() {
      note.textContent = [
        'Use an x86_64 server with curl installed.',
        os.value === 'almalinux' ? 'The installer applies the required SELinux file contexts.' : '',
        time.value === 'existing' ? 'The server clock must already be synchronized.'
          : os.value !== 'almalinux' && os.value ? 'Installing chrony may remove systemd-timesyncd.' : ''
      ].filter(Boolean).join(' ');
    }

    // A blocked server review disables creation until it is cleared; manual Add Server is unchanged otherwise.
    let blocked = false;
    const review = createServerReview({
      el, pill, announce, signal,
      onChange: state => {
        blocked = state.kind === 'blocked';
        submit.disabled = blocked;
        if (state.kind === 'ready' && Object.hasOwn(OS, state.family)) { os.value = state.family; notes(); }
        feedback.textContent = blocked ? 'The server review is blocked, so creating a session is disabled.' : '';
      }
    });

    async function create(replace = false) {
      if (writing || !os.value || blocked) return;
      const selection = { os: os.value, time_sync: time.value, replace };
      writing = true;
      submit.disabled = os.disabled = time.disabled = true;
      actions.replaceChildren();
      feedback.textContent = 'Creating enrollment session…';
      const result = await exchange(SESSIONS, signal, selection);
      writing = false;
      if (!current()) return;
      submit.disabled = os.disabled = time.disabled = false;
      const data = result.body;
      if (result.status === 201 && data?.api_version === '1' && isOnboardingSessionId(data.session_id)
          && typeof data.token === 'string' && /^[0-9a-f]{64}$/.test(data.token) && typeof data.install?.command === 'string'
          && !data.install.command.includes(data.token)) {
        sessionId = data.session_id;
        routeHash = `#/servers/add/${sessionId}`;
        // Associate this live view with the session without reinvoking the router.
        window.history.replaceState(null, '', routeHash);
        token = data.token;
        last = { state: 'issued', os: selection.os, install: data.install, expires_at: data.expires_at };
        present(last);
        showToken();
        progress.querySelector('h2').focus();
        schedule();
        return;
      }
      const error = data?.error;
      feedback.textContent = ERRORS[error?.code] ?? 'Could not confirm creation. Submit again to check for an active session.';
      if (isOnboardingSessionId(error?.session_id)) {
        actions.append(el('a', { class: 'btn', href: `#/servers/add/${error.session_id}` }, 'View active session'));
        if (error.code === 'session_active') {
          actions.append(el('button', { type: 'button', class: 'btn', onClick: () => {
            if (window.confirm('Replace the active enrollment session? Its token will stop working.')) void create(true);
          } }, 'Replace active session'));
        }
      }
    }

    os.addEventListener('change', notes);
    time.addEventListener('change', notes);
    form.addEventListener('submit', event => { event.preventDefault(); void create(); });
    form.append(el('label', { for: 'enrollment-os' }, 'Operating system'), os,
      el('label', { for: 'enrollment-time' }, 'Time synchronization'), time, note, submit, feedback, actions);
    setup.append(el('p', {}, 'Use this internal pilot on trusted local VMs.'), review.element, form);
    notes();
  }
  return { render };
}
