# Alerting (version 1.0, item 1)

Status: **agreed design**, November 20, 2026 (D1–D7 decided by the
project owner). Implementation follows the release order in D6: D3 in
Agent 0.3.13; alerting with Telegram built in Master 0.4.0
(`master/alert_engine.py`, `alert_telegram.py`, `alert_config.py`,
`infraguard_alerts.py`), verified in the lab November 21–22, 2026.

Roadmap: `docs/11-roadmap.md`.

## Goal

Tell a person when a server **or an application on it** needs attention,
once per problem, and again when it is fixed. Today the Master records
every problem but tells nobody.

Done when (from the roadmap): on the lab, a disk filled past its
threshold, a stopped service, a failing application check, a stopped
Agent and a stopped Master each produce **one** alert and **one**
resolved notice, with no duplicates, on Telegram.

## What the Master already records

Alerting adds no new data collection for servers. It reacts to two
records the Master already writes:

| Record | Written by | Where | Fields used |
|---|---|---|---|
| Component status change | receiver (`diagnostic_storage.py`) | `diagnostics/<agent>/changes/YYYY-MM-DD.jsonl` | `component`, `previous_status`, `new_status`, `timestamp` (when the Agent measured it), `recorded_at`, `delivery` (`delayed` or absent), `metrics` |
| Agent liveness change | fleet liveness timer (`fleet_liveness.py`, every 30 s) | `events/agent-status.jsonl` | `agent_id`, `previous_status`, `new_status` (online, stale, offline), `timestamp` |

Hostnames come from the registry (`registry/<agent>`).

Component statuses are `OK`, `WARNING` and `CRITICAL`. Any other value
(none is sent today) is treated as `WARNING`, so a broken check is never
silent.

### One change needed in what is recorded: per-item states

Two components report several items: **services** (one state per
monitored service, metrics `service_<name>`) and, from D7,
**applications** (one state per application check). Each item needs its
own incident: "cron stopped" and "nginx stopped" are two problems with
two resolved notices.

Today a change record is written only when the component's overall
status changes. If cron is already stopped (services CRITICAL) and
nginx then stops, the status stays CRITICAL and nothing is recorded, so
the second problem would never alert, and cron coming back would not
resolve anything.

Change: for components with items, the receiver also writes a change
record when any item's state changes, with `previous_items` and
`new_items` (item name to state). Other components are unchanged. This
is a small Master storage change, released with alerting.

## Architecture

```
receiver ──writes──> changes/*.jsonl ─┐
fleet liveness ─writes─> events/*.jsonl ─┤
                                       ▼
                    infraguard-alerts (timer, every 30 s)
                      1. read new records (cursor)
                      2. update incidents
                      3. queue notifications (outbox, one per channel)
                      4. send the outbox, with retries
                                       │
                         ┌─────────────┴─────────────┐
                         ▼                           ▼
                Telegram Bot API              email (SMTP), optional
```

- **A separate process, not part of the receiver.** The receiver handles
  one request at a time. A notification channel that takes 10 s to
  answer must never delay Agent messages. Alerting runs as its own
  systemd timer and service (`infraguard-alerts`), the same pattern as
  fleet liveness. It runs as the `infraguard-master` user and only reads
  what the receiver writes.
- **Driven by events, not by snapshots.** Reading only the latest state
  every 30 s would be simpler, but it would miss exactly what finding 10
  fixed. A disk that was CRITICAL from 03:10 to 03:30 while the Master
  was down is OK again by the time the results arrive; only the change
  log shows it happened.
- **A cursor so each record is handled once.** For every file it reads,
  the alerter saves the file's identity (device, inode and a hash of its
  first line) and the byte offset it has reached, in
  `alerts/cursor.json`. A run reads only complete lines past that offset.
  The incidents, the outbox, the engine state and the cursor are saved
  as one unit through `alerts/commit.json` (operator API, "Saving a
  run"): a crash before that record is durable repeats the work against
  unchanged files; after it, the next run completes the save first. The
  record's removal is synced before delivery, and every run (and every
  operator action) syncs `alerts/` before it acts, so an unsynced
  removal can never bring an older save back over later changes. A
  recreated file (new identity) is read from the start.
- **Latency.** A component change reaches Telegram within about 30 s.
  An Agent is offline 300 s after its last heartbeat, plus up to 30 s
  for fleet liveness and 30 s for alerting: about 6 minutes (D5).

## Incidents

An incident is one problem on one server, from the first bad result to
the return to OK. It is what the admin sees and closes.

- **Key:** Agent and component (`disk`, `cpu`, …); Agent, component and
  item for services and applications (`services/cron`,
  `applications/shop-web`); Agent and `liveness` for an offline Agent.
  At most one open incident per key.
- **Opened** by a change from OK (or from nothing, for a new Agent) to
  WARNING or CRITICAL, or by an Agent going offline. A new Agent whose
  first result is OK opens nothing.
- **Updated, not reopened**, when the severity changes while open
  (WARNING to CRITICAL or back). Raising the severity sends one
  notification; lowering it is recorded but sends none.
- **Resolved** by a change back to OK, or by the Agent coming back
  online. One "resolved" notification, with how long it lasted.
- **States:** `open`, `acknowledged` (the admin has seen it; no more
  reminders), `resolved` (automatic), `closed` (by the admin, with an
  optional note). Acknowledge and close are commands of the operator
  view (roadmap item 2); alerting stores the states from the start.
- **Times are the Agent's measurement times** (`timestamp`), not when
  the Master received them, so a delayed incident shows its real start
  and end.
- **While an Agent is offline**, its other incidents are left as they
  are (their state is unknown, not resolved); its notifications say
  "server offline" rather than listing every component: new problems,
  escalations and reminders for its components wait, and are sent when
  it is back if still open (Master 0.4.1).
- **An offline incident starts at the last heartbeat** (registry
  `last_seen`), not at the offline decision 5 minutes later, so "no
  heartbeat since" and the offline duration are right (Master 0.4.1).

Storage under `/var/lib/infraguard-master/alerts/`:

| Path | Content |
|---|---|
| `incidents/open/<incident-id>.json` | one file per open or acknowledged incident, written atomically |
| `incidents/history/YYYY-MM.jsonl` | resolved and closed incidents, kept 90 days |
| `outbox/<channel>/<time>-<id>.json` | notifications waiting to be sent, per channel |
| `cursor.json` | how far each source file has been read |
| `commit.json` | only while a run is saving: everything that run changed, completed by the next run if it stopped (operator API, "Saving a run") |
| `state.json` | time of the last run (Master outage report, below) |
| `silences.json` | maintenance silences of an Agent or every server (an administrator's file; the operator service cannot write it) |

## Noise control

The AlmaLinux lab Agent showed why this is needed: its connectivity
check went CRITICAL for one minute twice in one day (DNS lookups
timing out).

- **Hold time before notifying (D2, decided).** An incident is opened at
  once, but a notification is sent only if it is still open after the
  hold time for its severity: CRITICAL 0 s (at once), WARNING 10
  minutes, both configurable. A WARNING that resolves earlier sends
  nothing and is kept in the history as "short". A problem that lasted
  at least its hold time but ended before a run could send it (for
  example a CRITICAL during a Master outage under 5 minutes, whose
  results are not marked delayed) is sent once with both times
  ("... 04:52 to 04:54 UTC (2 min), already back to OK"); found in the
  Master 0.4.0 lab test, where it was first dropped.
- **Flapping.** An incident that reopens within 30 minutes of resolving
  reopens the same incident. After 3 reopenings in an hour, it is
  marked flapping: one "flapping" notification, then nothing until it
  has been stable (OK or not OK) for 30 minutes.
- **Reminders.** An open, unacknowledged incident is notified again
  every 24 hours (setting; 0 turns reminders off).
- **Delayed incidents.** Changes that arrive marked `delayed` send one
  notification per incident, labelled as reported late, with both times
  if it already ended. No hold time applies, since the incident is
  already history.
- **Maintenance silencing.** An entry in `alerts/silences.json` silences
  one Agent (`agent_id`), or every server (`*`), until a UTC time.
  Domain notifications have no Agent: `*` covers them, as does an entry
  whose `agent_id` is the literal `domain`. Incidents are still recorded,
  but no notification is sent for them meanwhile. For Agent incidents, an
  opening not sent goes out after the silence, if the problem is still
  active; any other notification held back is not sent later. Domain
  notifications are not dropped: they wait in the domain pending queue
  (at most 200, and the 24-hour age limit applies) and are sent after the
  silence ([domain monitoring](domain-master.md#notifications)). There is
  no summary at the end.
- **Silencing one occurrence.** An operator can silence one active
  incident for 5 minutes to 24 hours, with a reason (operator API,
  `silence`). The same rules apply to that occurrence only; already
  queued notifications are still delivered, and a reopening clears it.
- **Many at once.** If more than 20 notifications are queued for a
  channel in one run (for example the whole fleet offline because of a
  network fault), one summary is sent instead ("37 Agents offline: …"),
  each incident still recorded. This also keeps within Telegram's limit
  of about 20 messages a minute to one group.

## Delivery

### Telegram (first channel, D1)

- The admin creates a bot with Telegram's @BotFather (gives a **bot
  token**) and adds it to a chat or group (gives a **chat ID**). The
  setup steps below turn those into a working channel.
- Each notification is one HTTPS POST to
  `https://api.telegram.org/bot<token>/sendMessage` with `chat_id` and
  plain `text` (no Markdown or HTML, so a hostname or metric can never
  break the formatting). Python standard library only (`urllib`).
- Delivered when Telegram answers `"ok": true`. HTTP 429 carries
  `retry_after`, which the retry honours. HTTP 400 or 403 (wrong chat,
  bot removed from the group) is a configuration error: logged once as
  ERROR with Telegram's description, not retried every 30 s.
- A basic group that Telegram upgrades to a supergroup gets a new chat
  ID (`-100…`); Telegram then answers 400 with `migrate_to_chat_id`. The
  error line names the new ID and says to run `infraguard-alerts setup`.
- Messages are cut to Telegram's 4096-character limit.
- The Master needs outbound HTTPS to `api.telegram.org`. Some networks
  block Telegram; the test command shows that at setup, not during an
  incident.

### Email (second channel, D1)

- SMTP with STARTTLS (port 587) or TLS (465), username and password,
  sender and one or more recipients. Python standard library
  (`smtplib`). Turned on by adding `email` to `ALERT_CHANNELS`.
- Delivered means the relay accepted the message; what happens after is
  outside InfraGuard's view. Sender domain set up (SPF, DKIM) is the
  admin's, documented in the installation guide.
- Each channel has its own outbox and retries, so email being down
  never delays Telegram.

### For every channel

- **Outbox.** Every notification is written to the channel's outbox
  before any send is attempted, so a channel that is down loses nothing.
  Sent notifications are deleted; the log records one line per
  notification (incident, channel, result), never the message body or a
  secret.
- **Retries.** Failed sends are retried with backoff (30 s, 1, 2, 5,
  10 min, then every 10 min) for up to 24 hours, oldest first. The first
  failure is logged as WARN, and the recovery as INFO, as the Agent does
  for Master outages. After 24 hours the notification is dropped with
  one ERROR line.
- **Bounded run time.** Each run spends at most 20 s sending, with a
  10 s timeout per attempt, so a hanging channel never piles up runs.
- **Secrets.** The bot token and the SMTP password let anyone send as
  InfraGuard. They live in `/etc/infraguard-master/alerting.conf`, mode
  0640 root:infraguard-master, and are never logged (a URL containing
  the token is never logged either). HTTPS and TLS only.
- **What leaves the network.** A notification carries the server name,
  component, status, times and the key metric (for example "disk / at
  93%"). Telegram and mail providers store what they receive. The full
  metrics stay on the Master.

Example notifications:

```
[CRITICAL] infraguard-agent-debian: disk / at 93% (threshold 90%) since 15:42 UTC
[RESOLVED] infraguard-agent-debian: disk back to OK at 16:05 UTC (lasted 23 min)
[CRITICAL] infraguard-agent-ubuntu: service cron stopped since 15:50 UTC
[CRITICAL] infraguard-agent-alma: application shop-web: HTTP 503 from http://127.0.0.1:8080/health since 16:10 UTC
[OFFLINE] infraguard-agent-alma: no heartbeat since 15:41 UTC
[REPORTED LATE] infraguard-agent-ubuntu: services CRITICAL 03:10–03:30 UTC (resolved; Master was unreachable)
[MASTER] Alerting was not running from 03:05 to 03:31 UTC (26 min)
```

Each message starts with `ALERT_MASTER_NAME` when it is set, so alerts
from a lab and a production Master can share one chat.

## Application checks (D7, decided for version 1.0)

Server health does not show whether the application on it works: a
server can be fully OK while its web application answers HTTP 500.
Application checks run on the Agent, next to the application, and
report as a new component, `applications`.

- **Configured per server** in `agent.conf`, kept across upgrades like
  `SERVICES`, validated by the installer:

  ```
  APP_CHECKS="shop-web=http://127.0.0.1:8080/health shop-db=tcp:127.0.0.1:5432"
  ```

- **Check types for 1.0:**
  - `http` / `https`: CRITICAL unless the reply is 2xx or 3xx within
    5 s; the item metric records the HTTP code or the curl error, and the
    response time. HTTPS checks the certificate unless the check says
    `insecure` (lab only).
  - `tcp`: CRITICAL unless a connection opens within 5 s.
  - The services list (D3) already covers "is the application's systemd
    unit running".
- **Status:** each check is one item (`app_<name>` = OK or CRITICAL, with
  the reason); the component is CRITICAL if any item is CRITICAL. Each
  failing application is its own incident.
- **Cost:** one `curl` per HTTP check per diagnostic cycle; the Agent's
  current cost is about 0.3 s CPU per cycle. A limit of 10 checks per
  server keeps the cycle bounded.
- **Not in 1.0:** checking the response body, checks from outside the
  server (the roadmap's external HTTP, DNS and TLS checks after 1.0),
  and certificate-expiry warnings.

## When the Master itself is down (D4, decided)

The Master cannot report its own outage. Three cases:

1. **The receiver crashes or hangs, but the host is up.** A local check
   in each alerting run asks the receiver for a new health endpoint
   (`GET /api/v1/health`, which returns no data). Two failures in a row
   send "Master receiver not responding". systemd already restarts a
   crashed receiver (`Restart=on-failure`).
2. **The whole Master is down (host off, network cut).** Each alerting
   run calls an outside heartbeat URL (`ALERT_HEARTBEAT_URL`, off by
   default): a "dead man's switch" monitor, hosted or self-hosted (for
   example Healthchecks, which is open source). When the calls stop,
   that monitor notifies, and it can notify on Telegram too. Only a ping
   leaves the Master; no data.
3. **Afterwards.** Each run records its time in `state.json`. A run
   that finds the last one more than 5 minutes ago sends "Alerting was
   not running from … to …". This tells the admin about the gap even
   without the outside monitor, and the delayed results from the Agents
   fill in what happened meanwhile.

## Decisions

| | Decision | Status |
|---|---|---|
| D1 | Channels: Telegram first; email second, optional; both before 1.0 | Decided |
| D2 | CRITICAL notifies at once, WARNING after 10 minutes; configurable | Decided |
| D3 | A monitored service (in `SERVICES`) STOPPED or FAILED makes services CRITICAL; NOT_INSTALLED makes it WARNING. Agent change. Built in Agent 0.3.13, which also makes STARTING, STOPPING, INVALID_NAME and UNKNOWN a WARNING (a check that cannot answer is never silent) and leaves the time service out of the default list with `TIME_SYNC_MODE=existing` | Decided |
| D4 | Outside heartbeat monitor, optional, off by default; local receiver check and gap report always on | Decided |
| D5 | Alert when an Agent goes **offline** (about 6 minutes), not stale (2 minutes, which would fire on every restart) | Decided |
| D6 | Release order, below | Decided |
| D7 | Application checks (HTTP and TCP) in version 1.0 | Decided |

D6, release order (as decided November 20; steps 1–2 were built as
planned, the rest is superseded by the 1.0 plan of November 22 in
`docs/11-roadmap.md`: Master 0.4.1 and 0.4.2 became offline fixes and
the AlmaLinux Master, email is outside 1.0, application checks are step
4):

1. **Agent 0.3.13:** monitored service STOPPED/FAILED makes services
   CRITICAL (D3).
2. **Master 0.4.0:** per-item change records, health endpoint, alerting
   with Telegram, outbox, incidents, gap report and outside heartbeat.
   The timer is installed but sends nothing until `alerting.conf` has a
   channel.
3. **Master 0.4.1:** email channel.
4. **Agent 0.4.0 and Master 0.4.2:** application checks (D7); the
   Master accepts the `applications` component.

Each release goes through the release gate: tests, lab pass on every
target distribution, then commit and tag.

## Configuration

`/etc/infraguard-master/alerting.conf`:

```
ALERT_CHANNELS=telegram          # telegram, email, or both; empty = off
ALERT_MASTER_NAME=lab-master     # first word of every notification

ALERT_TELEGRAM_TOKEN=...         # secret, from @BotFather
ALERT_TELEGRAM_CHAT_ID=...

ALERT_SMTP_HOST=smtp.example.com
ALERT_SMTP_PORT=587
ALERT_SMTP_USER=...
ALERT_SMTP_PASSWORD=...          # secret
ALERT_EMAIL_FROM=infraguard@example.com
ALERT_EMAIL_TO=ops@example.com

ALERT_WARNING_HOLD=600           # seconds before a WARNING notifies
ALERT_CRITICAL_HOLD=0
ALERT_REMINDER_INTERVAL=86400    # 0 = no reminders
ALERT_HEARTBEAT_URL=             # D4, empty = off
```

The installer creates the file with no channel and keeps it on upgrades.
It is owned by root, group infraguard-master, mode 0640: the alerting
service can read it but not change it.

### Setup (decided November 20, 2026)

The Telegram settings are entered when the Master is installed, not by
editing the file:

1. Before installing, the admin creates the bot with @BotFather and adds
   it to the alert group (only possible by hand).
2. After a successful install, on an interactive terminal and only when
   no channel is configured yet, the installer asks
   "Set up Telegram alerts now? [y/N]".
3. `infraguard-alerts setup` then:
   - reads the bot token without showing it (never on a command line,
     never in `install.log`) and checks it with Telegram (`getMe`);
   - asks the admin to send `/start@<bot>` in the group, then lists the
     chats the bot can see, so the admin picks one instead of looking
     up an ID;
   - sends a test message and asks whether it arrived;
   - only then saves `alerting.conf` atomically.
4. Setup never makes the install fail: if Telegram cannot be reached or
   the token is wrong, the Master runs with alerting off and the
   installer prints how to run `infraguard-alerts setup` later.
   Upgrades and unattended installs never ask.

`infraguard-alerts setup` can be run again at any time to change the
token or group; `infraguard-alerts test` sends one test message with the
saved settings.

A settings page in a web dashboard comes later, after encrypted
transport and admin login (roadmap). The setup logic is one Python
module that both the command and a future dashboard use; a dashboard
will treat tokens as write-only (showing only their last characters).

## Tests

Automated, before any lab run:

- Each change type opens, updates or resolves the right incident; power
  lost at any step of a run's save, or of its completion, ends as if
  nothing was lost.
- Per-item states: a second service stopping while the first is still
  stopped opens a second incident; each recovery resolves only its own.
- Hold times: a WARNING that resolves within 10 minutes sends nothing; a
  CRITICAL sends at once.
- Flapping: the fourth reopening in an hour sends one "flapping"
  notification, then none.
- Delayed changes give one "reported late" notification with both times.
- A rotated event log and a new day's change file are read from the
  start; a partly written last line is left for the next run.
- The outbox survives a channel that is down; retries keep order and
  honour Telegram's `retry_after`; a 403 is logged once, not retried
  every run; after 24 h one ERROR; no secret appears in any log line.
- More than 20 notifications for a channel in one run become one summary.
- A local HTTPS listener stands in for the Telegram API in tests; a
  local SMTP listener for email.
- Application checks: 2xx OK, 5xx and timeout CRITICAL, TCP refused
  CRITICAL, more than 10 checks rejected by the installer.

Lab (the roadmap's "done when"), with a Telegram test group:

1. Fill a disk past 90% on one Agent, then free it: one CRITICAL, one
   RESOLVED.
2. Stop cron, then sshd, on one Agent; start cron, then sshd: two
   CRITICAL, two RESOLVED, each for its own service.
3. Stop the application behind an `APP_CHECKS` entry, then start it:
   one CRITICAL, one RESOLVED.
4. Stop one Agent for 10 minutes: one OFFLINE, one RESOLVED.
5. Stop the Master for 10 minutes while a disk goes CRITICAL and back:
   the outside monitor notifies; after restart, one gap report and one
   REPORTED LATE.
6. No duplicate notification in any test; nothing left in any outbox.

## Telegram settings from the panel

The panel can save, rotate, enable and test the Telegram channel through the
operator API ([Telegram settings](operator-api.md#telegram-settings-panel-setup)).
`alerting.conf` keeps its owner, group and mode; only a small root helper writes
it, and `ALERT_CREDENTIAL_REVISION` (not a secret) counts credential changes.
`infraguard-alerts setup` still sends its test message before saving; the
panel's save sends nothing and a test is an explicit, queued request.

**Changing the credentials.** Three ways, all safe for a test queued meanwhile:
- the panel (through the root helper) and `sudo infraguard-alerts setup` both change the file under the same lock
  (`alerting.conf.lock`) and add 1 to `ALERT_CREDENTIAL_REVISION`. `setup` re-reads the file under the lock before its
  final write and refuses, writing nothing, if the panel, another setup or a hand edit changed the revision, token or
  chat while it waited for the confirmation ("Run setup again"); if the lock is held it says so and writes nothing;
- a hand edit of the token or chat is supported only if you also add 1 to `ALERT_CREDENTIAL_REVISION` (and hold the
  lock, for example `flock alerting.conf.lock -c '...'`, if the panel might write at the same moment). As a safety net,
  the engine keeps a digest of the configured token and chat in its own state: if they change without a new
  revision it logs a warning and ends every waiting test as `superseded`, so a test requested for the old chat is not
  sent to the new one. Queued alerts are not affected beyond the usual retry reset.

## Not in this design

- Channels other than Telegram and email.
- Per-Agent or per-component routing (different chats for different
  teams): later.
- Correlation ("these 37 offline Agents share one switch"): after 1.0.
- The acknowledge, close and silence commands: operator view (item 2),
  using the files defined here.
