"""Focused loopback browser regressions for the InfraGuard main read-only UI slice:
master/panel/static/servers.js, master-status.js, panel.js, and panel.css.

Serves the real static modules plus synthetic contract-shaped Operator API v1
GET endpoints on a loopback-only HTTP server and drives them in headless Chrome
at desktop (1280x800) and mobile (375x812, 390x844) viewports.

    PYTHONDONTWRITEBYTECODE=1 python3 -m unittest tests.test_panel_main_ui -v
"""

import functools
import html
import http.server
import json
import os
import re
import shutil
import subprocess
import tempfile
import threading
import time
import unittest
from pathlib import Path
from urllib.parse import parse_qs, urlsplit

ROOT = Path(__file__).resolve().parents[1]
STATIC = ROOT / "master" / "panel" / "static"
HARNESS = ROOT / "tests" / "fixtures" / "panel_main_ui.html"
PAGE = "/panel_main_ui.html"


TELEGRAM_SUITE = r"""
    async function runTelegramSuite() {
      const prefix = '/api/v1/operator/alerting/telegram';
      const TOKEN = '123456789:' + 'S'.repeat(35);        // synthetic, never a real bot
      const TOKEN2 = '987654321:' + 'R'.repeat(35);
      const CHAT = '-1009998887776';
      const originalFetch = fetch.bind(window);
      const originalTimeout = setTimeout.bind(window);
      window.setTimeout = (callback, delay, ...args) => originalTimeout(callback, delay === 5000 ? 60 : delay, ...args);
      document.head.append(Object.assign(document.createElement('meta'), { name: 'infraguard-csrf', content: 'test-csrf' }));
      const screen = document.getElementById('screen');
      const byId = id => document.getElementById(id);
      const set = (id, value) => { const input = byId(id); input.value = value; input.dispatchEvent(new Event('input', { bubbles: true })); };
      const text = () => screen.innerText;
      const feedback = () => byId('telegram-feedback').textContent;
      const server = { revision: 0, configured: false, enabled: false, backlog: 2, test: null, down: false };
      const calls = [];
      const reply = (status, body) => new Response(JSON.stringify({ api_version: '1', ...body }), { status });
      const credentials = () => ({ state: server.configured ? 'configured' : 'unset', revision: server.revision,
        enabled: server.enabled, masked: server.configured ? '***7776' : null });
      const testId = n => String(n).repeat(32).slice(0, 32);
      window.fetch = async (path, init = {}) => {
        const p = String(path);
        if (!p.startsWith(prefix)) return originalFetch(path, init);
        const method = (init.method || 'GET').toUpperCase();
        const action = p.slice(prefix.length + 1);
        calls.push({ method, path: p, action, body: init.body ? String(init.body) : null,
          csrf: init.headers ? init.headers['X-CSRF-Token'] : null });
        if (method === 'GET') return reply(200, { telegram: { credentials: credentials(), test: server.test } });
        if (server.down) return reply(503, { error: { code: 'helper_unavailable', message: 'unreachable detail' } });
        const data = JSON.parse(init.body);
        if (data.revision !== server.revision) return reply(409, { error: { code: 'stale_revision', message: 'x' }, revision: server.revision });
        if (action === 'credentials') {
          server.configured = true; server.revision += 1;
          return reply(200, { credentials: credentials(), changed: true, audit: 'recorded' });
        }
        if (action === 'enabled') {
          if (data.enabled && server.backlog && !data.acknowledge_backlog) {
            return reply(409, { error: { code: 'backlog_unacknowledged', message: 'x' }, backlog: server.backlog });
          }
          server.enabled = data.enabled;
          return reply(200, { credentials: credentials(), changed: true, audit: 'recorded' });
        }
        if (server.test && server.test.state === 'queued') return reply(409, { error: { code: 'test_pending', message: 'x' } });
        const at = Date.now() / 1000;
        server.test = { id: testId(server.revision), state: 'queued', code: null, revision: server.revision, requested_at: at, finished_at: null };
        return reply(202, { test: { id: server.test.id, state: 'queued', revision: server.revision, requested_at: at }, audit: 'recorded' });
      };

      await waitFor(() => Boolean(byId('servers-search')), 'initial servers');
      await setScenario('alerting_notifications_expiring');
      await goHash('#/notifications');
      await waitFor(() => Boolean(byId('telegram-settings')) && byId('telegram-save') && !byId('telegram-save').disabled, 'telegram card');

      const token = byId('telegram-token');
      check('token field is a write-only password field with a label, autocomplete off',
        token.type === 'password' && token.autocomplete === 'off' && Boolean(document.querySelector('label[for="telegram-token"]'))
        && Boolean(document.querySelector('label[for="telegram-chat"]')) && Boolean(document.querySelector('label[for="telegram-name"]')));
      check('not configured: pill, no masked chat, test and enable unavailable',
        text().includes('Not configured') && byId('telegram-test').disabled && byId('telegram-enable').disabled
        && byId('telegram-save').textContent === 'Save credentials' && text().includes('Saving sends no message'));
      checkNoOverflow('telegram card 375px');

      set('telegram-token', 'not-a-token'); set('telegram-chat', CHAT);
      byId('telegram-form').requestSubmit();
      await tick(40);
      check('bad token refused locally: names the field, echoes nothing, sends nothing',
        feedback().includes('bot token') && !feedback().includes('not-a-token') && calls.filter(c => c.method === 'POST').length === 0);

      set('telegram-token', TOKEN); set('telegram-chat', CHAT);
      byId('telegram-form').requestSubmit();
      await waitFor(() => byId('telegram-save').textContent === 'Rotate credentials', 'saved');
      const saves = calls.filter(c => c.action === 'credentials');
      check('one credentials POST with revision 0 and the CSRF header; token only in that body',
        saves.length === 1 && saves[0].csrf === 'test-csrf' && JSON.parse(saves[0].body).revision === 0
        && JSON.parse(saves[0].body).bot_token === TOKEN && calls.filter(c => c.body && c.body.includes(TOKEN)).length === 1);
      check('after save: token field cleared, saved pill, masked chat, revision, "no message was sent"',
        byId('telegram-token').value === '' && text().includes('Credentials saved') && text().includes('***7776')
        && feedback().includes('No message was sent') && feedback().includes('stay disabled') && !server.enabled);
      check('token appears nowhere: page HTML, text, attributes, storage, URLs',
        !document.documentElement.outerHTML.includes(TOKEN) && !text().includes(TOKEN)
        && !JSON.stringify({ ...localStorage }).includes(TOKEN) && !JSON.stringify({ ...sessionStorage }).includes(TOKEN)
        && !calls.some(c => c.path.includes(TOKEN) || c.path.includes('?')) && !window.location.href.includes(TOKEN));

      set('telegram-token', TOKEN2); set('telegram-chat', CHAT);
      byId('telegram-form').requestSubmit();
      await waitFor(() => /Settings revision\s*2/i.test(text()), 'rotated');
      check('rotation sends the current revision and leaves alerts disabled',
        JSON.parse(calls.filter(c => c.action === 'credentials')[1].body).revision === 1 && !server.enabled
        && !document.documentElement.outerHTML.includes(TOKEN2));

      byId('telegram-enable').click();
      await waitFor(() => !byId('telegram-confirm').hidden, 'backlog confirmation');
      const confirmCalls = calls.filter(c => c.action === 'enabled');
      check('enabling asks first without acknowledgement; the confirmation names the backlog and takes focus',
        confirmCalls.length === 1 && !('acknowledge_backlog' in JSON.parse(confirmCalls[0].body))
        && byId('telegram-confirm').textContent.includes('2 open problems were never sent')
        && document.activeElement.id === 'telegram-confirm-heading' && !server.enabled);
      byId('telegram-confirm-no').click();
      await tick(30);
      check('cancel sends nothing and returns focus to Enable',
        byId('telegram-confirm').hidden && document.activeElement.id === 'telegram-enable'
        && calls.filter(c => c.action === 'enabled').length === 1 && !server.enabled);
      byId('telegram-enable').click();
      await waitFor(() => !byId('telegram-confirm').hidden, 'backlog confirmation again');
      byId('telegram-confirm-yes').click();
      await waitFor(() => server.enabled && byId('telegram-enable').textContent === 'Disable alerts', 'enabled');
      const acked = calls.filter(c => c.action === 'enabled').at(-1);
      check('confirming sends acknowledge_backlog true; alerts enabled',
        JSON.parse(acked.body).acknowledge_backlog === true && text().includes('Alerts enabled') && byId('telegram-confirm').hidden);

      byId('telegram-test').click();
      await waitFor(() => feedback().includes('Test queued') && byId('telegram-test').disabled, 'test queued');
      check('test request is explicit, carries the revision, shows queued and cannot be repeated meanwhile',
        JSON.parse(calls.find(c => c.action === 'test').body).revision === 2 && text().includes('Queued')
        && byId('telegram-test').disabled && feedback().includes('queued'));
      originalTimeout(() => { server.test = { ...server.test, state: 'sent', finished_at: Date.now() / 1000 }; }, 150);
      await waitFor(() => text().includes('Telegram accepted the message'), 'sent result');
      check('polling shows the redacted result; the test can be queued again',
        text().includes('Sent') && !byId('telegram-test').disabled && !text().includes(CHAT) && !text().includes(TOKEN2)
        && feedback().includes('Test sent'));

      byId('telegram-test').click();
      await waitFor(() => server.test && server.test.state === 'queued' && byId('telegram-test').disabled, 'second test');
      originalTimeout(() => { server.test = { ...server.test, state: 'failed', code: 'unauthorized', finished_at: Date.now() / 1000 }; }, 100);
      await waitFor(() => text().includes('Failed:'), 'failed result');
      check('a failed test shows only a code and fixed wording',
        text().includes('Telegram refused the bot token (unauthorized)') && !text().includes('unreachable detail'));

      byId('telegram-test').click();
      await waitFor(() => server.test && server.test.state === 'queued' && byId('telegram-test').disabled, 'third test');
      originalTimeout(() => { server.test = { ...server.test, state: 'superseded', finished_at: Date.now() / 1000 }; }, 100);
      await waitFor(() => text().includes('credentials changed before this test was sent'), 'superseded result');
      check('a superseded test says nothing was sent', text().includes('nothing was sent'));

      server.revision += 1;                                  // changed elsewhere
      byId('telegram-test').click();
      await waitFor(() => feedback().includes('changed elsewhere') && /Settings revision\s*3/i.test(text()), 'stale revision');
      check('a stale revision reloads the settings and says so', !server.test || server.test.state !== 'queued');

      server.down = true;
      set('telegram-token', TOKEN); set('telegram-chat', CHAT);
      byId('telegram-form').requestSubmit();
      await waitFor(() => feedback().includes('helper cannot be reached'), 'helper down');
      check('a failed save clears the token, claims nothing and never shows server text',
        byId('telegram-token').value === '' && feedback().includes('Enter the token again')
        && !feedback().includes('unreachable detail') && !document.documentElement.outerHTML.includes(TOKEN));
      server.down = false;

      const client = await import('/static/telegram-client.js');
      const good = { api_version: '1', telegram: { credentials: { state: 'configured', revision: 1, enabled: false, masked: '***7776' }, test: null } };
      const secretMask = JSON.parse(JSON.stringify(good)); secretMask.telegram.credentials.masked = TOKEN;
      const extra = JSON.parse(JSON.stringify(good)); extra.telegram.credentials.bot_token = TOKEN;
      check('client accepts the exact shape and rejects a token-looking mask',
        client.readState(200, good).kind === 'state' && client.readState(200, secretMask).kind === 'unavailable');
      check('client keeps only allowlisted fields',
        !JSON.stringify(client.readState(200, extra)).includes(TOKEN)
        && client.readAction(409, { api_version: '1', error: { code: 'test_too_soon', message: 'x' }, retry_after: 31 }, 'test').retryAfter === 31
        && client.readAction(200, { api_version: '1', credentials: good.telegram.credentials, changed: 'yes', audit: 'recorded' }, 'enabled').kind === 'invalid');
      check('writes are never sent as GET and never carry the token in a query',
        calls.every(c => (c.method === 'GET') === (c.path === prefix)));
      checkNoOverflow('telegram flow 375px');
    }
"""

NOTIFICATIONS_SUITE = r"""
    async function runNotificationsSuite() {
      const screen = document.getElementById('screen');
      const origFetch = window.fetch.bind(window);
      let nonGet = 0;
      window.fetch = async (u, init) => {
        if (init && init.method && String(init.method).toUpperCase() !== 'GET') nonGet += 1;
        const res = await origFetch(u, init);
        if (String(u).endsWith('/api/v1/operator/alerting/status') && res.status === 200) {
          const body = await res.json();
          if (body.alerting && body.alerting.evidence === 'fresh' && body.alerting.age_seconds === 118) {
            body.alerting.generated_at = Date.now() / 1000 - 118;
          }
          return new Response(JSON.stringify(body), { status: 200, headers: { 'Content-Type': 'application/json' } });
        }
        return res;
      };
      await waitFor(() => Boolean(document.getElementById('servers-search')), 'initial servers');
      const nav = [...document.querySelectorAll('nav[aria-label="Master panel"] a[data-nav="master"]')];
      check('nav link points to #/notifications',
        nav.length === 1 && nav[0].getAttribute('href') === '#/notifications' && nav[0].textContent === 'Notifications');

      await setScenario('alerting_notifications_expiring');
      await goHash('#/notifications');
      await waitFor(() => Boolean(document.getElementById('notifications-delivery')), 'notifications view');
      const deliveryEl = document.getElementById('notifications-delivery');
      check('masked route, domain link, no duplicate stats, read-only',
        deliveryEl.textContent.includes('***4321') && deliveryEl.textContent.includes('chat_migrated')
        && Boolean(deliveryEl.querySelector('a[href="#/domains/billing.com/notifications"]'))
        && !screen.querySelector('.stats')
        && [...screen.querySelectorAll('form, input, select, textarea')].every(node => node.closest('#telegram-settings'))
        && nonGet === 0);
      checkMasterScope('notifications');
      checkNoOverflow('notifications 375px');

      const nowS = Math.floor(Date.now() / 1000);
      const base = { evidence: 'fresh', generated_at: nowS - 10, age_seconds: 10, max_age_seconds: 120, run_interval_seconds: 30,
        alerting_enabled: true, channels: ['telegram'],
        global: { destination_configured: true, masked: '***7890', delivery: 'no_recent_failure', reason: null, failing_since: null, dropped_at: null, queued: 0 },
        routes: [], preferences: { state: 'ok', hold: null, held_notes: 0, suppressed: 0, legacy: 0, unattributed_queued: 0 }, domains: {} };
      const badRoute = validateAlertingProjection({ api_version: '1', alerting: { ...base, routes: [{ masked: '-1001234567890', delivery: 'failing', reason: null, queued: 1 }] } }, nowS);
      const badReason = validateAlertingProjection({ api_version: '1', alerting: { ...base, global: { ...base.global, delivery: 'config_error', reason: 'token 123456789:ABC' } } }, nowS);
      const badDomain = validateAlertingProjection({ api_version: '1', alerting: { ...base, domains: { 'bad domain': { destination: 'global', current: null, earlier_queued: 0 } } } }, nowS);
      check('rejects raw chat ID, raw reason, and invalid domain',
        badRoute.evidence === 'invalid' && badReason.evidence === 'invalid' && badDomain.evidence === 'invalid'
        && badRoute.routes === null && badDomain.domains === null);

      await waitFor(() => !document.getElementById('master-global-channel')
        && !document.getElementById('notifications-delivery')
        && Boolean(document.getElementById('master-evidence-banner')?.textContent.includes('Evidence stale')),
        'in-place stale expiry', 3500);
      const staleBanner = document.getElementById('master-evidence-banner');
      check('degrades to stale in place and withdraws claims',
        Boolean(staleBanner) && staleBanner.textContent.includes('Evidence stale') && staleBanner.textContent.includes('not healthy')
        && !document.getElementById('master-global-channel') && !document.getElementById('notifications-delivery'));

      await setScenario('normal');
      await goHash('#/master');
      await waitFor(() => Boolean(document.getElementById('master-global-channel')), 'legacy master alias');
      check('legacy #/master alias loads Notifications view',
        nav[0].getAttribute('aria-current') === 'page' && document.getElementById('page-title').textContent === 'Notifications');

      await setScenario('alerting_notifications_expiring');
      await goHash('#/notifications');
      await waitFor(() => Boolean(document.getElementById('notifications-delivery')?.textContent.includes('***4321')), 'expiring before leave');
      await goHash('#/servers');
      await waitFor(() => Boolean(document.getElementById('servers-search')), 'servers after leave');
      await tick(2200);
      check('route switch cancels expiry timer without overwriting Servers',
        Boolean(document.getElementById('servers-search')) && !document.getElementById('master-evidence-banner'));
    }
"""

ONBOARDING_SUITE = r"""
    async function runOnboardingSuite() {
      const id = '4af00940-16d5-4845-a677-71e57710cc40';
      const other = '4af00940-16d5-4845-a677-71e57710cc41';
      const token = '9'.repeat(64);
      const install = { command: 'echo ' + 'install-agent-'.repeat(35), side_effects: ['Provision the Master CA.'] };
      const prefix = '/api/v1/operator/onboarding/sessions';
      const originalFetch = fetch.bind(window);
      const originalTimeout = setTimeout.bind(window);
      const calls = [];
      let state = 'issued';
      let active = false;
      let confirm = false;
      let clipboard = '';
      window.confirm = () => confirm;
      window.setTimeout = (callback, delay, ...args) => originalTimeout(callback, delay === 5000 ? 65 : delay, ...args);
      Object.defineProperty(navigator, 'clipboard', { configurable: true,
        value: { writeText: async text => { clipboard = text; } } });
      document.head.append(Object.assign(document.createElement('meta'), {
        name: 'infraguard-csrf', content: 'test-csrf'
      }));
      const reply = (status, body) => new Response(JSON.stringify({ api_version: '1', ...body }), { status });
      window.fetch = async (path, init) => {
        if (!String(path).startsWith(prefix)) return originalFetch(path, init);
        calls.push([path, init]);
        if (path === prefix && init.method === 'POST') {
          if (active && !JSON.parse(init.body).replace) {
            return reply(409, { error: { code: 'session_active', session_id: id } });
          }
          active = true;
          return reply(201, { session_id: id, token, install, expires_at: 2000000000 });
        }
        if (path === prefix + '/' + id + '/cancel') {
          state = 'cancelled';
          return reply(200, { session_id: id, state });
        }
        if (state === 'unknown') return reply(503, { error: { code: 'state_unavailable' } });
        if (path === prefix + '/' + other && state !== 'expired' && state !== 'failed' && state !== 'replaced') {
          return reply(404, { error: { code: 'unknown_session' } });
        }
        const claimed = ['claimed', 'enrolled', 'reporting'].includes(state);
        return reply(200, {
          session_id: path.split('/').at(-1), state, install, expires_at: 2000000000, os: 'debian',
          claim: claimed ? { agent_id: AGENT_DB02, hostname: 'pilot-server', key_fingerprint: '56a34988236cb6a1' } : null,
          liveness: state === 'reporting' ? 'stale' : null,
          first_heartbeat_at: state === 'reporting' ? '2026-11-29T09:29:44Z' : null,
          failure: state === 'failed' ? { code: 'claim_incomplete' } : null
        });
      };

      const screen = document.getElementById('screen');
      const text = () => screen.innerText;
      const button = label => [...screen.querySelectorAll('button')].find(el => el.textContent === label);
      const tokenField = () => document.getElementById('enrollment-token');
      const create = async os => {
        const select = document.getElementById('enrollment-os');
        select.value = os;
        select.dispatchEvent(new Event('change'));
        button('Create enrollment session').click();
      };

      await waitFor(() => screen.querySelector('a[href="#/servers/add"]'), 'Add Server entry');
      screen.querySelector('a[href="#/servers/add"]').click();
      await waitFor(() => document.getElementById('enrollment-os'), 'OS selection');
      check('heading receives focus on Add Server', document.activeElement.id === 'page-title');
      const osOptions = [...document.getElementById('enrollment-os').options].slice(1);
      check('OS picker identifies families without versions',
        osOptions.map(el => el.value).join(',') === 'ubuntu,debian,almalinux'
        && osOptions.map(el => el.textContent).join(',') === 'Ubuntu,Debian,AlmaLinux');
      await create('debian');
      await waitFor(() => Boolean(tokenField()), 'initial token');
      check('separate token and command', tokenField().value === token && !text().includes(token)
        && document.getElementById('onboarding-command').innerText === install.command);
      check('only session ID in hash and no browser storage', location.hash === '#/servers/add/' + id
        && !location.href.includes(token) && !Object.values(localStorage).join('').includes(token)
        && !Object.values(sessionStorage).join('').includes(token));
      check('protected create request with selected defaults', calls[0][1].headers['X-CSRF-Token'] === 'test-csrf'
        && calls[0][1].cache === 'no-store' && JSON.stringify(JSON.parse(calls[0][1].body)) ===
           JSON.stringify({ os: 'debian', time_sync: 'chrony', replace: false }));
      check('progress explains first contact', text().includes('Installation progress is not visible here until the server contacts the Master.'));
      checkNoOverflow('Add Server command and token');
      button('Copy token').click();
      await waitFor(() => text().includes('Token copied.'), 'copy feedback');
      check('explicit copy copies the token', clipboard === token);
      state = 'unknown';
      await waitFor(() => text().includes('Current status unknown'), 'temporary outage with a token');
      check('outage hides the unconfirmed token and actions', tokenField().closest('[hidden]')
        && !button('Copy command') && !button('Cancel session'));
      state = 'issued';
      await waitFor(() => button('Cancel session'), 'recover from temporary outage');
      check('confirmed issued session restores the in-memory token', !tokenField().closest('[hidden]'));

      document.getElementById('refresh-btn').click();
      await waitFor(() => Boolean(document.getElementById('onboarding-command')), 'restored command');
      check('reload restores command without redisplaying token', !tokenField()
        && document.getElementById('onboarding-command').innerText === install.command);
      button('Cancel session').click();
      check('declining confirmation does not cancel', calls.every(([url]) => !url.endsWith('/cancel')));

      state = 'claimed';
      await waitFor(() => text().includes('Token claimed'), 'claimed state');
      check('claimed identity is visible with comparison prompt and cannot be cancelled',
        text().includes('pilot-server') && text().includes(AGENT_DB02) && text().includes('56a34988236cb6a1')
        && text().includes('Compare the Agent ID') && !button('Cancel session'));
      state = 'unknown';
      await waitFor(() => text().includes('Current status unknown'), 'unknown status');
      check('outage retains last confirmed state', text().includes('Last confirmed: Token claimed'));
      check('outage hides copy action and presents command as history', !button('Copy command')
        && text().includes('Previous installation command') && !text().includes('Run this command'));
      state = 'enrolled';
      await waitFor(() => text().includes('waiting for the first heartbeat'), 'enrolled state');
      check('enrolled is not yet reporting', !text().includes('First accepted heartbeat'));
      state = 'reporting';
      await waitFor(() => text().includes('first heartbeat accepted'), 'reporting state');
      check('first accepted heartbeat and liveness are distinct', text().includes('Liveness at last check')
        && text().includes('stale') && text().includes('2026-11-29T09:29:44Z'));
      const stoppedAt = calls.length;
      await tick(150);
      check('polling stops after first heartbeat', calls.length === stoppedAt);

      state = 'issued';
      await goHash('#/servers/add');
      await waitFor(() => document.getElementById('enrollment-os'), 'new setup');
      await create('almalinux');
      await waitFor(() => button('Replace active session'), 'active conflict');
      check('active conflict links to current session', screen.querySelector('a[href="#/servers/add/' + id + '"]'));
      button('Replace active session').click();
      check('declining confirmation does not replace', calls.every(([, init]) => !init.body || !JSON.parse(init.body).replace));
      confirm = true;
      button('Replace active session').click();
      await waitFor(() => Boolean(tokenField()), 'replacement token');
      check('confirmed replacement posts replace true with CSRF', calls.some(([path, init]) =>
        path === prefix && init.body && JSON.parse(init.body).replace === true && init.headers['X-CSRF-Token'] === 'test-csrf'));
      window.dispatchEvent(new Event('pagehide'));
      check('pagehide scrubs enrollment token before history can cache the page', !tokenField());
      document.getElementById('refresh-btn').click();
      await waitFor(() => button('Cancel session'), 'issued session');
      button('Cancel session').click();
      await waitFor(() => text().includes('Session cancelled'), 'cancelled state');
      check('successful cancellation has visible feedback', text().includes('Cancellation request completed.'));
      check('confirmed cancellation posts empty JSON with CSRF', calls.some(([path, init]) =>
        path.endsWith('/cancel') && init.body === '{}' && init.headers['X-CSRF-Token'] === 'test-csrf'));
      for (const [next, label] of [['expired', 'Session expired'], ['replaced', 'Session replaced'], ['failed', 'Enrollment failed']]) {
        state = next;
        document.getElementById('refresh-btn').click();
        await waitFor(() => text().includes(label), next);
        check('terminal state ' + next + ' hides token and command action',
          !tokenField() && !button('Copy command') && !text().includes('Run this command'));
      }
      state = 'issued';
      await goHash('#/servers/add/' + other);
      await waitFor(() => text().includes('Master no longer has this session'), 'missing session');
      check('missing session is unknown', text().includes('Current status unknown'));
      await goHash('#/servers/add/malformed-id');
      await waitFor(() => text().includes('Unknown enrollment session route'), 'invalid session ID');
      check('invalid session ID is not sent to gateway', calls.every(([url]) => !url.includes('malformed-id')));
    }
"""

BROWSER_TIMEOUT = 120
VIRTUAL_TIME_MS = 25000
BROWSERS = ("google-chrome", "google-chrome-stable", "chromium", "chromium-browser")

AGENT_DB02 = "11111111-1111-4111-8111-111111111101"
AGENT_EDGE01 = "11111111-1111-4111-8111-111111111102"
AGENT_EDGE02 = "11111111-1111-4111-8111-111111111103"
AGENT_WORKER03 = "11111111-1111-4111-8111-111111111104"
AGENT_WORKER04 = "11111111-1111-4111-8111-111111111105"
AGENT_WORKER05 = "11111111-1111-4111-8111-111111111106"

AGENTS = [
    {
        "agent_id": AGENT_DB02, "hostname": "db-02", "agent_version": "0.3.13",
        "liveness": "online", "last_seen": "2026-11-29T09:29:42Z",
        "enrolled_at": "2026-11-10T08:00:00Z", "highest_severity": "CRITICAL",
        "problems": [{"component": "disk", "severity": "CRITICAL"},
                     {"component": "services", "severity": "WARNING"}],
        "components": [
            {"component": "cpu", "status": "OK", "observed_at": "2026-11-29T09:29:30Z",
             "delivery": "live", "metrics": {"usage_pct": "34"}},
            {"component": "disk", "status": "CRITICAL", "observed_at": "2026-11-29T09:29:30Z",
             "delivery": "live", "metrics": {"mount": "/", "used_pct": "94"}},
            {"component": "services", "status": "WARNING", "observed_at": "2026-11-29T09:29:30Z",
             "delivery": "live", "metrics": {"degraded": "pgbouncer"}},
        ],
        "recent_changes": [
            {"component": "services", "previous_status": "OK", "new_status": "WARNING",
             "observed_at": "2026-11-29T09:10:00Z", "recorded_at": "2026-11-29T09:10:02Z",
             "delivery": "live", "items": {"pgbouncer": "activating"}},
            {"component": "disk", "previous_status": "WARNING", "new_status": "CRITICAL",
             "observed_at": "2026-11-29T08:40:00Z", "recorded_at": "2026-11-29T08:40:03Z",
             "delivery": "live"},
        ],
    },
    {
        "agent_id": AGENT_EDGE01, "hostname": "edge-01", "agent_version": "0.3.13",
        "liveness": "online", "last_seen": "2026-11-29T09:29:51Z",
        "enrolled_at": "2026-11-08T12:15:00Z", "highest_severity": "OK",
        "problems": [], "components": [], "recent_changes": [],
    },
    {
        "agent_id": AGENT_EDGE02, "hostname": "edge-02", "agent_version": None,
        "liveness": "never_seen", "last_seen": None,
        "enrolled_at": "2026-11-29T09:12:00Z", "highest_severity": "OK",
        "problems": [], "components": [], "recent_changes": [],
    },
    {
        "agent_id": AGENT_WORKER03, "hostname": "worker-03", "agent_version": "0.3.12",
        "liveness": "stale", "last_seen": "2026-11-29T09:22:10Z",
        "enrolled_at": "2026-11-05T14:00:00Z", "highest_severity": "WARNING",
        "problems": [{"component": "memory", "severity": "WARNING"}],
        "components": [
            {"component": "memory", "status": "WARNING", "observed_at": "2026-11-29T09:18:00Z",
             "delivery": "delayed", "metrics": {"used_pct": "88"}},
        ],
        "recent_changes": [
            {"component": "memory", "previous_status": "OK", "new_status": "WARNING",
             "observed_at": "2026-11-29T09:18:00Z", "recorded_at": "2026-11-29T09:22:00Z",
             "delivery": "delayed"},
        ],
    },
    {
        "agent_id": AGENT_WORKER04, "hostname": "worker-04", "agent_version": "0.3.13",
        "liveness": "offline", "last_seen": "2026-11-29T08:55:00Z",
        "enrolled_at": "2026-11-05T14:05:00Z", "highest_severity": "CRITICAL",
        "problems": [{"component": "liveness", "severity": "CRITICAL"}],
        "components": [], "recent_changes": [],
    },
    {
        "agent_id": AGENT_WORKER05, "hostname": "worker-05", "agent_version": None,
        "liveness": "unknown", "last_seen": "2026-11-29T08:10:00Z",
        "enrolled_at": "2026-11-05T14:10:00Z", "highest_severity": "OK",
        "problems": [], "components": [], "recent_changes": [],
    },
]

INCIDENTS = [
    {
        "incident_id": "a1b2c3d4e5f60718293a4b5c6d7e8f04", "revision": "3e2f109876543210",
        "agent_id": AGENT_DB02, "hostname": "db-02", "component": "disk", "item": "/",
        "severity": "CRITICAL", "peak_severity": "CRITICAL", "summary": "disk / at 94%",
        "condition": "active", "condition_since": "2026-11-29T08:40:00Z", "recovered_at": None,
        "lifecycle": "closed", "acknowledged_at": "2026-11-29T08:45:00Z",
        "acknowledged_by": {"uid": 1001, "user": "ops-oncall"},
        "closed_at": "2026-11-29T08:52:00Z", "closed_by": {"uid": 1001, "user": "ops-oncall"},
        "close_reason": "WAL cleanup running", "silenced_until": None,
        "incident_silence": {
            "until": "2026-11-29T10:30:00Z", "muted_at": "2026-11-29T09:30:00Z",
            "muted_by": {"uid": 1001, "user": "ops-oncall"}, "reason": "disk drain", "minutes": 60,
        },
        "notified": True, "reported_late": False, "flapping": False, "source": "current",
        "timeline": [{"at": "2026-11-29T08:40:00Z", "event": "condition_started"}],
    },
    {
        "incident_id": "a1b2c3d4e5f60718293a4b5c6d7e8f01", "revision": "9f8e7d6c5b4a3210",
        "agent_id": AGENT_DB02, "hostname": "db-02", "component": "services", "item": "pgbouncer",
        "severity": "WARNING", "peak_severity": "WARNING", "summary": "service pgbouncer activating",
        "condition": "active", "condition_since": "2026-11-29T09:10:00Z", "recovered_at": None,
        "lifecycle": "open", "acknowledged_at": None, "acknowledged_by": None,
        "closed_at": None, "closed_by": None, "close_reason": None,
        "silenced_until": None, "incident_silence": None,
        "notified": True, "reported_late": False, "flapping": False, "source": "current",
        "timeline": [{"at": "2026-11-29T09:10:00Z", "event": "condition_started"}],
    },
]


def find_browser():
    for name in BROWSERS:
        path = shutil.which(name)
        if path:
            return path
    return None


def alerting_payload(scenario, now_s):
    empty = {
        "generated_at": None, "age_seconds": None, "max_age_seconds": 120,
        "run_interval_seconds": None, "alerting_enabled": None, "channels": None,
        "global": None, "routes": None, "preferences": None, "domains": None,
    }
    if scenario == "alerting_missing":
        return 200, {"api_version": "1", "alerting": {"evidence": "missing", **empty}}
    if scenario == "alerting_unreadable":
        return 200, {"api_version": "1", "alerting": {"evidence": "unreadable", **empty}}
    if scenario == "alerting_invalid":
        return 200, {"api_version": "1", "alerting": {"evidence": "invalid", **empty}}
    if scenario == "alerting_stale":
        return 200, {"api_version": "1", "alerting": {
            **empty, "evidence": "stale", "generated_at": now_s - 300, "age_seconds": 300}}
    if scenario == "alerting_future":
        return 200, {"api_version": "1", "alerting": {
            **empty, "evidence": "future", "generated_at": now_s + 90, "age_seconds": None}}
    if scenario == "alerting_502":
        return 502, {"api_version": "1", "error": {
            "code": "upstream_invalid", "message": "The operator API answer is not valid."}}
    if scenario == "alerting_503":
        return 503, {"api_version": "1", "error": {
            "code": "upstream_unavailable", "message": "The operator API cannot be reached."}}
    if scenario == "alerting_504":
        return 504, {"api_version": "1", "error": {
            "code": "upstream_timeout", "message": "The operator API did not answer in time."}}
    if scenario == "alerting_notifications_expiring":
        return 200, {
            "api_version": "1",
            "alerting": {
                "evidence": "fresh", "generated_at": now_s - 118, "age_seconds": 118,
                "max_age_seconds": 120, "run_interval_seconds": 30,
                "alerting_enabled": True, "channels": ["telegram"],
                "global": {
                    "destination_configured": True, "masked": "***7890",
                    "delivery": "no_recent_failure", "reason": None,
                    "failing_since": None, "dropped_at": None, "queued": 0,
                },
                "routes": [{"masked": "***4321", "delivery": "config_error", "reason": "chat_migrated",
                            "failing_since": now_s - 900, "dropped_at": None, "queued": 2}],
                "preferences": {"state": "ok", "hold": None, "held_notes": 0,
                                "adopted": {"billing.com": 2, "example.com": 1},
                                "suppressed": 0, "legacy": 0, "unattributed_queued": 3},
                "domains": {
                    "billing.com": {"destination": "chat", "current": {
                        "delivery": "config_error", "reason": "chat_migrated",
                        "failing_since": now_s - 900, "dropped_at": None, "queued": 2}, "earlier_queued": 1},
                    "example.com": {"destination": "global", "current": None, "earlier_queued": 0},
                },
            },
        }

    gen = now_s - 250 if scenario == "alerting_client_stale" else now_s - 12
    is_ce = scenario == "alerting_config_error"
    is_dis = scenario == "alerting_disabled"
    return 200, {
        "api_version": "1",
        "alerting": {
            "evidence": "fresh", "generated_at": gen, "age_seconds": 12,
            "max_age_seconds": 120, "run_interval_seconds": 30,
            "alerting_enabled": not is_dis, "channels": [] if is_dis else ["telegram"],
            "global": {
                "destination_configured": not is_dis, "masked": None if is_dis else "***7890",
                "delivery": "disabled" if is_dis else ("config_error" if is_ce else "no_recent_failure"),
                "reason": "chat_migrated" if is_ce else None,
                "failing_since": now_s - 1800 if is_ce else None,
                "dropped_at": None, "queued": 2 if is_ce else 0,
            },
            "routes": [],
            "preferences": {
                "state": "ok", "hold": "alerting_disabled" if is_dis else ("silenced" if is_ce else None),
                "held_notes": 3 if is_ce else 0, "adopted": {},
                "suppressed": 0, "legacy": 0,
                "unattributed_queued": None if (is_ce or is_dis) else 0,
            },
            "domains": {},
        },
    }


IMPORT_SUITE = r"""
    async function runImportSuite() {
      const PRE = '/api/v1/panel/domains/import/preview';
      const ADD = '/api/v1/panel/domains/import/add';
      const originalFetch = fetch.bind(window);
      document.head.append(Object.assign(document.createElement('meta'), { name: 'infraguard-csrf', content: 'test-csrf' }));
      const screen = document.getElementById('screen');
      const byId = id => document.getElementById(id);
      const text = () => screen.innerText;
      const feedback = () => byId('import-feedback').textContent;
      const inv = sites => JSON.stringify({ schema: 'infraguard.domain-inventory', schema_version: 1,
        source: { kind: 'aapanel', label: 'dssa-lab-111' }, sites });
      const EXAMPLE = inv([{ name: 'example.com', aliases: ['www.example.com'] }]);
      const MIXED = inv([{ name: 'shop-lab.com' }, { name: 'igr-tenant.com', aliases: ['www.igr-tenant.com'] },
        { name: 'igr-tenant.example.test', aliases: ['www.igr-tenant.example.test'] }]);
      const saved = new Set();
      const calls = [];
      let down = false;
      const reply = (status, body) => new Response(JSON.stringify({ api_version: '1', ...body }), { status });
      const names = parsed => {
        const out = new Map();
        for (const site of parsed.sites) for (const host of [site.name, ...(site.aliases || [])]) {
          const www = host.startsWith('www.'); const apex = www ? host.slice(4) : host;
          out.set(apex, out.get(apex) || www);
        }
        return out;
      };
      const row = (domain, www) => {
        const ok = /^[a-z0-9-]+\.com$/.test(domain);
        return { domain, include_www: www, status: !ok ? 'invalid' : saved.has(domain) ? 'already_present' : 'new',
          errors: ok ? [] : ['domain: must be a registered .com name such as example.com'] };
      };
      window.fetch = async (path, init = {}) => {
        const p = String(path);
        if (p !== PRE && p !== ADD) return originalFetch(path, init);
        const body = JSON.parse(init.body);
        calls.push({ path: p, body: init.body, csrf: init.headers ? init.headers['X-CSRF-Token'] : null });
        if (down && p === ADD) throw new TypeError('network');
        if (body.inventory.source && body.inventory.source.api_key) {
          return reply(422, { import: { status: 'invalid', problems: ['source.api_key: unknown field'] }, error: { code: 'invalid_inventory', message: 'x' } });
        }
        const items = [...names(body.inventory)].map(([d, w]) => row(d, w));
        if (p === PRE) return reply(200, { import: { status: 'preview', items, revision: saved.size ? 1 : 0, ignored_hostnames: 0 } });
        const added = [];
        for (const d of body.selected) {
          const item = items.find(i => i.domain === d);
          if (item && item.status === 'new') { saved.add(d); added.push({ ...item, status: 'added' }); }
        }
        return reply(200, { import: { status: added.length ? 'saved' : 'unchanged', items: added, revision: added.length ? 1 : 0 } });
      };

      await waitFor(() => Boolean(byId('servers-search')), 'initial servers');
      await goHash('#/domains/import');
      await waitFor(() => Boolean(byId('import-inventory')), 'import view');
      check('heading, labelled textarea, hint without a credential field, no table yet',
        Boolean(document.querySelector('label[for="import-inventory"]')) && text().includes('Import domains')
        && text().includes('no credentials belong here') && !document.querySelector('table'));
      checkNoOverflow('import view 375px');

      const type = value => { const area = byId('import-inventory'); area.value = value; area.dispatchEvent(new Event('input', { bubbles: true })); };
      type('{not json'); byId('import-preview').click(); await tick(40);
      check('invalid JSON is refused locally and sends nothing', feedback().includes('not valid JSON') && calls.length === 0);

      type(JSON.stringify({ ...JSON.parse(EXAMPLE), source: { kind: 'aapanel', label: 'x', api_key: 'SECRET-VALUE-XYZ' } }));
      byId('import-preview').click();
      await waitFor(() => feedback().includes('documented format'), 'refused preview');
      check('refused inventory shows a code-chosen message and never echoes the value',
        !text().includes('SECRET-VALUE') && !text().includes('api_key') && !document.querySelector('table'));

      type(EXAMPLE); byId('import-preview').click();
      await waitFor(() => Boolean(document.querySelector('table')), 'preview table');
      const first = calls[calls.length - 1];
      check('preview POST carries the CSRF header and only the inventory', first.path === PRE && first.csrf === 'test-csrf'
        && Object.keys(JSON.parse(first.body)).join() === 'inventory');
      check('example.com: one new row, www noted, selected, nothing added yet',
        document.querySelectorAll('tbody tr').length === 1 && text().includes('example.com') && /also checks www/i.test(text())
        && byId('import-example.com').checked && byId('import-add').textContent === 'Add 1 selected'
        && feedback().includes('Nothing was added') && saved.size === 0);

      down = true; byId('import-add').click();
      await waitFor(() => byId('import-add') && byId('import-add').textContent === 'Retry add', 'unresolved add');
      const firstAdd = calls.filter(c => c.path === ADD)[0];
      check('a network failure keeps the selection and offers Retry add with the same request', feedback().includes('not confirmed') && saved.size === 0);
      down = false; byId('import-add').click();
      await waitFor(() => feedback().includes('1 domain added'), 'add done');
      const adds = calls.filter(c => c.path === ADD);
      const bodyOf = c => JSON.parse(c.body);
      check('retry resent the identical body (same request ID); body is request_id, inventory, selected only',
        adds.length === 2 && adds[0].body === adds[1].body && adds[1].csrf === 'test-csrf'
        && Object.keys(bodyOf(adds[1])).sort().join() === 'inventory,request_id,selected' && bodyOf(adds[1]).selected.join() === 'example.com');
      check('result: configuration revision, no crontab, no notification; list refreshed to Already monitored',
        feedback().includes('revision 1') && feedback().includes('no notification was sent') && text().includes('Already monitored')
        && !byId('import-example.com') && byId('import-add').disabled);

      type(MIXED); byId('import-preview').click();
      await waitFor(() => document.querySelectorAll('tbody tr').length === 3, 'mixed preview');
      check('mixed inventory: new rows selectable, the .test site is Not accepted with the reason and no checkbox',
        Boolean(byId('import-shop-lab.com')) && Boolean(byId('import-igr-tenant.com'))
        && !byId('import-igr-tenant.example.test') && text().includes('Not accepted') && text().includes('registered .com name'));
      byId('import-shop-lab.com').click();
      check('unchecking changes the button count', byId('import-add').textContent === 'Add 1 selected');
      byId('import-add').click();
      await waitFor(() => feedback().includes('1 domain added'), 'second add');
      const adds2 = calls.filter(c => c.path === ADD);
      check('a different selection is a new request with a new request ID',
        bodyOf(adds2[2]).request_id !== bodyOf(adds2[0]).request_id && bodyOf(adds2[2]).selected.join() === 'igr-tenant.com');
      check('no markup injected from text (names are text nodes)', !screen.querySelector('script, img'));
      checkNoOverflow('import preview 375px');
    }
"""



REVIEW_SUITE = r"""
    async function runReviewSuite() {
      const PRE = '/api/v1/panel/onboarding/analysis/preview';
      const SESSIONS = '/api/v1/operator/onboarding/sessions';
      const id = '4af00940-16d5-4845-a677-71e57710cc40';
      const originalFetch = fetch.bind(window);
      document.head.append(Object.assign(document.createElement('meta'), { name: 'infraguard-csrf', content: 'test-csrf' }));
      const screen = document.getElementById('screen');
      const byId = i => document.getElementById(i);
      const text = () => screen.innerText;
      const calls = [];
      const row = (port, role, owner, confidence, bind = '0.0.0.0') => ({ port, bind, role, owner, confidence, verified: false });
      const readyReview = { label: 'dssa-lab-111', os: { id: 'ubuntu', version_id: '22.04', family: 'ubuntu' }, package_manager: 'apt-get',
        init_system: 'systemd', panels: ['aapanel'],
        web_server: { name: 'nginx', version: 'nginx/1.28.3', unit: 'nginx.service', exe: '/www/server/nginx/sbin/nginx', service_state: 'active', confidence: 'inferred',
          attribution: 'inferred_from_unit_and_port', verified: false, ports: [80] },
        listeners: [row(22, 'other', null, 'unknown'), row(80, 'web', null, 'unknown'), row(28760, 'other', null, 'unknown')],
        blockers: [], warnings: [{ code: 'release_not_exercised', message: 'x' }, { code: 'ownership_unverified', message: 'x' }],
        ready: true, enrollment: { os: 'ubuntu' } };
      const blockedReview = { ...readyReview, os: { id: 'alpine', version_id: null, family: null }, package_manager: 'apk', init_system: 'openrc', web_server: null,
        blockers: [{ code: 'unsupported_os', message: 'x' }, { code: 'unsupported_package_manager', message: 'x' }, { code: 'systemd_missing', message: 'x' }],
        warnings: [], ready: false, enrollment: null };
      const reply = (status, body) => new Response(JSON.stringify({ api_version: '1', ...body }), { status });
      window.fetch = async (path, init = {}) => {
        const p = String(path);
        if (p !== PRE && !p.startsWith(SESSIONS)) return originalFetch(path, init);
        calls.push({ path: p, method: (init.method || 'GET').toUpperCase(), body: init.body ? String(init.body) : null,
          csrf: init.headers ? init.headers['X-CSRF-Token'] : null });
        if (p === PRE) {
          const doc = JSON.parse(init.body).analysis;
          if (doc.password) return reply(422, { analysis: { valid: false, problems: ['password: unknown field'], review: null }, error: { code: 'invalid_analysis', message: 'x' } });
          const label = doc.source.label;
          const review = doc.os.id === 'alpine' ? blockedReview
            : label === 'claimed' ? { ...readyReview, web_server: { ...readyReview.web_server, confidence: 'reported_confirmed', attribution: 'reported_by_source' } }
            : label === 'verified-lie' ? { ...readyReview, web_server: { ...readyReview.web_server, verified: true } } : readyReview;
          return reply(200, { analysis: { valid: true, problems: [], review } });
        }
        if (p === SESSIONS && init.method === 'POST') {
          return reply(201, { session_id: id, token: '9'.repeat(64), install: { command: 'echo install' }, expires_at: 2000000000 });
        }
        return reply(200, { session_id: id, state: 'issued', install: { command: 'echo install' }, expires_at: 2000000000, os: 'ubuntu', claim: null });
      };
      const lab = { schema: 'infraguard.server-analysis', schema_version: 1, source: { kind: 'dssa', label: 'dssa-lab-111' }, os: { id: 'ubuntu', version_id: '22.04' },
        package_manager: 'apt-get', init_system: 'systemd', panels: ['aapanel'], web_servers: [], listeners: [] };
      const type = value => { const a = byId('review-input'); a.value = value; a.dispatchEvent(new Event('input', { bubbles: true })); };
      const review = async value => {
        const n = calls.filter(c => c.path === PRE).length;
        type(value); byId('review-run').click();
        let local = false;
        try { JSON.parse(value); } catch { local = true; }
        if (local) { await tick(60); return; }
        await waitFor(() => calls.filter(c => c.path === PRE).length > n, 'review request');
        await tick(80);
      };
      const submitForm = () => byId('enrollment-os').form.requestSubmit();

      await waitFor(() => Boolean(byId('servers-search')), 'initial servers');
      await goHash('#/servers/add');
      await waitFor(() => Boolean(byId('enrollment-os')) && Boolean(byId('server-review')), 'add server with review');
      check('manual Add Server is unchanged: review is a collapsed optional step and creation is enabled',
        !byId('server-review').open && /Review a server first \(optional\)/.test(byId('server-review').querySelector('summary').textContent)
        && !document.querySelector('#enrollment-os').form.querySelector('button[type=submit]').disabled && byId('enrollment-os').options.length === 4);
      checkNoOverflow('add server with review 375px');

      byId('server-review').open = true;
      await review('{not json');
      check('invalid JSON is refused locally and sends nothing', /not one JSON object/.test(text()) && calls.length === 0);

      await review(JSON.stringify({ ...lab, password: 'SECRET-VALUE-XYZ' }));
      check('refused analysis: code-chosen message, value never echoed',
        /not in the documented format/.test(text()) && !text().includes('SECRET-VALUE') && !byId('review-verdict'));

      await review(JSON.stringify({ ...lab, os: { id: 'alpine' } }));
      const submit = byId('enrollment-os').form.querySelector('button[type=submit]');
      check('blocked review: blockers shown, creation disabled, no use button',
        /Blocked/.test(byId('review-verdict').textContent) && byId('review-blockers').querySelectorAll('li').length === 3
        && submit.disabled && !byId('review-use') && /disabled while this review is blocked/.test(text()));
      const before = calls.length;
      submitForm(); await tick(60);
      check('a blocked review cannot create a session even by submitting the form', calls.filter(c => c.path === SESSIONS).length === 0 && calls.length === before);
      byId('review-clear').click(); await tick(40);
      check('clearing the review restores manual creation', !submit.disabled && !byId('review-verdict'));

      await review(JSON.stringify(lab));
      check('ready review: inferred web server, warnings, listener table with panel role and evidence',
        /Ready/.test(byId('review-verdict').textContent) && /nginx/.test(byId('review-web').textContent) && /inferred/.test(byId('review-web').textContent)
        && byId('review-warnings').querySelectorAll('li').length === 2 && /does not verify/.test(byId('review-warnings').textContent)
        && /inferred from the active service and a listener/.test(byId('review-web').textContent) && /Inferred · unverified/.test(byId('review-web').textContent)
        && /does not verify which process holds a port/.test(byId('review-unverified').textContent)
        && [...document.querySelectorAll('#server-review tbody tr')].some(r => /80/.test(r.innerText) && /web/.test(r.innerText) && /not reported/.test(r.innerText))
        && !submit.disabled && byId('enrollment-os').value === '');
      await review(JSON.stringify({ ...lab, source: { kind: 'dssa', label: 'claimed' } }));
      check('a source-claimed confirmation is labelled as reported and not verified by InfraGuard, never plain "confirmed"',
        /Reported confirmed · not verified by InfraGuard/.test(byId('review-web').textContent) && !/\bConfirmed\b/.test(byId('review-web').textContent)
        && /attribution reported by the source/.test(byId('review-web').textContent));
      await review(JSON.stringify({ ...lab, source: { kind: 'dssa', label: 'verified-lie' } }));
      check('an answer that claims InfraGuard verified ownership is not accepted', /not understood/.test(text()) && !byId('review-web'));
      await review(JSON.stringify(lab));
      const first = calls.filter(c => c.path === PRE).pop();
      check('review POST: CSRF header, body is only the analysis', first.csrf === 'test-csrf' && Object.keys(JSON.parse(first.body)).join() === 'analysis');
      byId('review-use').click(); await tick(40);
      check('using the review selects Ubuntu in the existing form, nothing sent to the Master',
        byId('enrollment-os').value === 'ubuntu' && calls.filter(c => c.path === SESSIONS).length === 0);

      submitForm();
      await waitFor(() => Boolean(byId('enrollment-token')), 'session created');
      const create = calls.filter(c => c.path === SESSIONS && c.method === 'POST')[0];
      check('handoff: the existing create call has only os, time_sync, replace (no analysis data) and the CSRF header',
        Object.keys(JSON.parse(create.body)).sort().join() === 'os,replace,time_sync' && JSON.parse(create.body).os === 'ubuntu'
        && create.csrf === 'test-csrf' && !/nginx|28760|dssa/.test(create.body));
      check('existing polling and install command still render', /Waiting for the server/.test(text()) && Boolean(byId('onboarding-command')));
      check('no markup injected from the analysis text', !screen.querySelector('script, img'));
    }
"""



class SyntheticMainHandler(http.server.BaseHTTPRequestHandler):
    """Serves only the harness page, master/panel/static assets, and synthetic
    GET Operator API v1 routes on loopback."""

    def __init__(self, *args, state, **kwargs):
        self.state = state
        super().__init__(*args, **kwargs)

    def log_message(self, fmt, *args):
        pass

    def send_bytes(self, status, data, content_type):
        self.send_response(status)
        self.send_header("Content-Type", content_type)
        self.send_header("Content-Length", str(len(data)))
        self.send_header("Cache-Control", "no-store")
        self.end_headers()
        self.wfile.write(data)

    def send_json(self, status, body):
        data = (json.dumps(body) + "\n").encode("utf-8")
        self.send_bytes(status, data, "application/json; charset=utf-8")

    def do_GET(self):
        parsed = urlsplit(self.path)
        path = parsed.path
        qs = parse_qs(parsed.query, keep_blank_values=True)

        if path == PAGE:
            page = HARNESS.read_text()
            if qs.get("suite") == ["onboarding"]:
                page = page.replace("    try {\n      if (mode === 'desktop')", ONBOARDING_SUITE
                                    + "    try {\n      if (mode === 'onboarding') await runOnboardingSuite();\n"
                                    + "      else if (mode === 'desktop')")
            elif qs.get("suite") == ["telegram"]:
                page = page.replace("    try {\n      if (mode === 'desktop')", TELEGRAM_SUITE
                                    + "    try {\n      if (mode === 'telegram') await runTelegramSuite();\n"
                                    + "      else if (mode === 'desktop')")
            elif qs.get("suite") == ["review"]:
                page = page.replace("    try {\n      if (mode === 'desktop')", REVIEW_SUITE
                                    + "    try {\n      if (mode === 'review') await runReviewSuite();\n"
                                    + "      else if (mode === 'desktop')")
            elif qs.get("suite") == ["import"]:
                page = page.replace("    try {\n      if (mode === 'desktop')", IMPORT_SUITE
                                    + "    try {\n      if (mode === 'import') await runImportSuite();\n"
                                    + "      else if (mode === 'desktop')")
            elif qs.get("suite") == ["notifications"]:
                page = page.replace("    try {\n      if (mode === 'desktop')", NOTIFICATIONS_SUITE
                                    + "    try {\n      if (mode === 'notifications') await runNotificationsSuite();\n"
                                    + "      else if (mode === 'desktop')")
            return self.send_bytes(200, page.encode("utf-8"), "text/html; charset=utf-8")

        if path.startswith("/static/"):
            target = (STATIC / path[len("/static/"):]).resolve()
            if target.is_file() and STATIC.resolve() in target.parents:
                ctype = "text/css; charset=utf-8" if target.suffix == ".css" else "text/javascript; charset=utf-8"
                return self.send_bytes(200, target.read_bytes(), ctype)
            return self.send_bytes(404, b"Not found\n", "text/plain; charset=utf-8")

        if path.startswith("/__scenario/"):
            self.state["scenario"] = path[len("/__scenario/"):]
            return self.send_json(200, {"scenario": self.state["scenario"]})

        if path == "/__counts":
            return self.send_json(200, {"total": self.state["api_calls"]})

        if not path.startswith("/api/v1/operator/"):
            return self.send_bytes(404, b"Not found\n", "text/plain; charset=utf-8")

        self.state["api_calls"] += 1
        scenario = self.state["scenario"]
        if scenario == "slow":
            time.sleep(0.25)

        if scenario == "unauthorized":
            return self.send_json(401, {"api_version": "1", "error": {
                "code": "unauthenticated", "message": "Sign in to use the panel."}})
        if scenario == "forbidden":
            return self.send_json(403, {"api_version": "1", "error": {
                "code": "forbidden", "message": "Access denied."}})
        if scenario == "bad_gateway":
            return self.send_json(502, {"api_version": "1", "error": {
                "code": "upstream_invalid", "message": "The operator API answer is not valid."}})
        if scenario == "unavailable":
            return self.send_json(503, {"api_version": "1", "error": {
                "code": "state_unavailable", "message": "Master state cannot be read."}})
        if scenario == "timeout":
            return self.send_json(504, {"api_version": "1", "error": {
                "code": "upstream_timeout", "message": "The operator API did not answer in time."}})

        if path == "/api/v1/operator/alerting/telegram":
            return self.send_json(200, {"api_version": "1", "telegram": {
                "credentials": {"state": "unset", "revision": 0, "enabled": False, "masked": None},
                "test": None}})

        if path == "/api/v1/operator/alerting/status":
            status, body = alerting_payload(scenario, int(time.time()))
            return self.send_json(status, body)

        if path == "/api/v1/operator/agents":
            if scenario == "empty":
                return self.send_json(200, {"api_version": "1", "agents": [], "next_cursor": None})
            limit = int((qs.get("limit") or ["4"])[0])
            cursor = (qs.get("cursor") or [None])[0]
            if cursor == "page2" and scenario == "page2_503":
                return self.send_json(503, {"api_version": "1", "error": {
                    "code": "state_unavailable", "message": "Second page unavailable."}})
            if cursor == "page2" and scenario == "page2_504":
                return self.send_json(504, {"api_version": "1", "error": {
                    "code": "upstream_timeout", "message": "Second page timed out."}})
            offset = 4 if cursor == "page2" else 0
            page = AGENTS[offset:offset + limit]
            next_c = "page2" if offset + limit < len(AGENTS) else None
            summaries = [{k: v for k, v in a.items() if k not in ("components", "recent_changes")}
                         for a in page]
            return self.send_json(200, {"api_version": "1", "agents": summaries, "next_cursor": next_c})

        if path.startswith("/api/v1/operator/agents/"):
            agent_id = path[len("/api/v1/operator/agents/"):]
            found = next((a for a in AGENTS if a["agent_id"] == agent_id), None)
            if found is None:
                return self.send_json(404, {"api_version": "1", "error": {
                    "code": "not_found", "message": "Agent not found."}})
            return self.send_json(200, {"api_version": "1", "agent": found})

        if path == "/api/v1/operator/incidents":
            if scenario == "incidents_503":
                return self.send_json(503, {"api_version": "1", "error": {
                    "code": "state_unavailable", "message": "Alerting state is unavailable."}})
            if scenario == "partial_join":
                cursor = (qs.get("cursor") or [None])[0]
                next_c = "p2" if cursor is None else "p3"
                return self.send_json(200, {"api_version": "1", "incidents": INCIDENTS[:1], "next_cursor": next_c})
            return self.send_json(200, {"api_version": "1", "incidents": INCIDENTS, "next_cursor": None})

        return self.send_json(404, {"api_version": "1", "error": {
            "code": "not_found", "message": "No such endpoint."}})


def read_result(dom):
    match = re.search(r'<pre id="result"[^>]*>(.*?)</pre>', dom, re.S)
    if not match:
        return None
    text = html.unescape(match.group(1)).strip()
    if text == "PENDING":
        return None
    return json.loads(text)


EXPECTED_DESKTOP_CHECKS = 68
EXPECTED_MOBILE_CHECKS = 10


@unittest.skipUnless(find_browser(), "no Chrome or Chromium binary on PATH; browser checks skipped")
class MainReadOnlyUIBrowserTests(unittest.TestCase):

    def setUp(self):
        self.state = {"scenario": "normal", "api_calls": 0}
        handler = functools.partial(SyntheticMainHandler, state=self.state)
        self.server = http.server.ThreadingHTTPServer(("127.0.0.1", 0), handler)
        self.server.daemon_threads = True
        thread = threading.Thread(target=self.server.serve_forever, daemon=True)
        thread.start()

        def stop():
            self.server.shutdown()
            self.server.server_close()
            thread.join(timeout=5)

        self.addCleanup(stop)

    def run_suite(self, suite, width, height, frame=False):
        self.state["scenario"] = "normal"
        self.state["api_calls"] = 0
        port = self.server.server_address[1]
        win_w = max(width, 600) if frame else width
        win_h = max(height + 100, 960) if frame else height
        query = f"suite={suite}&frame={width}x{height}" if frame else f"suite={suite}"
        with tempfile.TemporaryDirectory(prefix="ig-main-ui-") as profile:
            command = [
                find_browser(), "--headless=new", "--disable-gpu", "--no-first-run",
                "--no-default-browser-check", "--disable-extensions", "--disable-background-networking",
                f"--user-data-dir={profile}", f"--window-size={win_w},{win_h}",
                "--enable-logging=stderr", "--v=0",
                f"--virtual-time-budget={VIRTUAL_TIME_MS}", "--dump-dom",
                f"http://127.0.0.1:{port}{PAGE}?{query}",
            ]
            done = subprocess.run(command, capture_output=True, text=True, timeout=BROWSER_TIMEOUT,
                                  stdin=subprocess.DEVNULL, env={**os.environ, "TZ": "UTC"})
        self.assertEqual(done.returncode, 0, f"Chrome exited {done.returncode}: {done.stderr[-1500:]}")
        console = [line for line in done.stderr.splitlines()
                   if "CONSOLE" in line and re.search(r"Uncaught|TypeError|ReferenceError|SyntaxError", line)]
        self.assertEqual(console, [], f"browser console errors: {console}")
        result = read_result(done.stdout)
        self.assertIsNotNone(result, f"harness output missing or PENDING: {done.stderr[-800:]}")
        self.assertEqual(result["errors"], [], f"page errors: {result['errors']}")
        failures = "\n".join(f"{f['name']}: {f['detail']}" for f in result["failures"])
        self.assertEqual(result["failed"], 0, f"failed checks ({suite}):\n{failures}")
        self.assertEqual(result["viewport"]["width"], width, f"unexpected viewport width: {result['viewport']}")
        return result

    def test_desktop_1280x800_servers_detail_and_master_status(self):
        result = self.run_suite("desktop", 1280, 800)
        self.assertEqual(result["total"], EXPECTED_DESKTOP_CHECKS)

    def test_mobile_375x812_responsive_and_back_navigation(self):
        result = self.run_suite("mobile375", 375, 812, frame=True)
        self.assertEqual(result["total"], EXPECTED_MOBILE_CHECKS)

    def test_add_server_at_375px_with_synthetic_enrollment_states(self):
        self.assertEqual(self.run_suite("onboarding", 375, 812, frame=True)["total"], 29)

    def test_notifications_delivery_view_375px(self):
        self.assertEqual(self.run_suite("notifications", 375, 812, frame=True)["total"], 8)

    def test_telegram_settings_card_375px(self):
        self.assertEqual(self.run_suite("telegram", 375, 812, frame=True)["total"], 21)

    def test_server_review_and_enrollment_handoff_375px(self):
        self.assertEqual(self.run_suite("review", 375, 812, frame=True)["total"], 15)

    def test_domain_import_view_375px(self):
        self.assertEqual(self.run_suite("import", 375, 812, frame=True)["total"], 14)

    def test_mobile_390x844_responsive_and_split_failure(self):
        result = self.run_suite("mobile390", 390, 844, frame=True)
        self.assertEqual(result["total"], EXPECTED_MOBILE_CHECKS)


class MainUITestSelfChecks(unittest.TestCase):

    def test_paths_exist_and_no_home_leak(self):
        for rel in ("master/panel/static/servers.js", "master/panel/static/master-status.js",
                    "master/panel/static/panel.js", "master/panel/static/panel.css",
                    "tests/fixtures/panel_main_ui.html"):
            self.assertTrue((ROOT / rel).is_file(), rel)
        self.assertNotIn(str(Path.home()), HARNESS.read_text())

    def test_pending_and_result_parser(self):
        self.assertIsNone(read_result('<pre id="result">PENDING</pre>'))
        self.assertEqual(read_result('<pre id="result">{"total":2,"failed":0}</pre>'),
                         {"total": 2, "failed": 0})


if __name__ == "__main__":
    unittest.main()
