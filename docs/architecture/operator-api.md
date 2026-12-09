# Operator API contract (version 1)

Status: **installed as a service from Master 0.4.5** (roadmap step 2).
Reads, plus three writes on incidents: **acknowledge**, **close** and
**silence** (one occurrence's notifications, for a bounded time). Design: "operator, security and application checks" (roadmap steps 2–4, the design notes kept outside the repository).

The CLI (`infraguard-operator`) and, later, the web UI use this contract;
neither reads Master state files directly.

| Code | File |
|---|---|
| Read projections | `master/operator_view.py` |
| Socket server and routes | `master/operator_api.py` |
| Write actions (acknowledge) | `master/operator_actions.py` |
| Command line | `master/infraguard_operator.py` |
| Tests (synthetic state, temporary socket) | `tests/test_operator_view.py`, `tests/test_operator_api.py`, `tests/test_operator_cli.py`, `tests/test_operator_actions.py`, fixtures in `tests/operator_fixtures.py` |

## Transport and access

- HTTP/1.1 with JSON over a **Master-local Unix socket**, never a network
  port. Default path `/run/infraguard-operator/operator.sock`
  (`INFRAGUARD_OPERATOR_SOCKET` overrides it).
- The socket is created with mode **0660**: only its owner and group can
  connect. The group is **`infraguard-operator`**, a dedicated group
  created by the Master installer (decided by the owner on 2026-11-25).
  Its members can use the API and nothing else: they cannot read the
  bot token in `alerting.conf` or the raw state files, which stay
  limited to the `infraguard-master` service account. The later web UI's
  service account joins this group; a read-only viewer group can be
  added later because the API knows each caller's user ID.
- The server reads each caller's user ID from the socket
  (`SO_PEERCRED`). The write slice records it in audit entries.
- The socket's whole lifecycle (reclaiming a stale socket, bind, listen,
  removal on exit) happens under an exclusive `flock` on
  `operator.sock.lock`, held for the server's lifetime. A second
  instance is refused before it looks at the socket ("already
  running"), so concurrent starts have exactly one winner and a socket
  that is bound but not yet listening is never taken for a stale one.
  The kernel releases the lock when a process dies, even by `SIGKILL`,
  so a crash never blocks the next start. The lock file is never
  deleted; a symbolic link at its path is refused.
- A socket left by a stopped server is replaced only when it is
  demonstrably stale: connecting is refused by the kernel
  (`ECONNREFUSED`). Any other probe failure (no permission, a full
  backlog, a timeout) cannot rule out a live server, so the new server
  refuses to start and leaves the path alone. A live socket also makes a
  second server refuse to start, and any file that is not a socket is
  never touched.
- On exit a server removes only the socket it created (same device,
  inode and change time), never one a replacement instance has put at
  the path since.
- One request at a time. Two separate limits:
  - **Request head:** 10 s of inactivity per receive (the socket
    timeout); targets over 2048 characters are refused.
  - **Request body:** this API uses no body, but one that is framed
    acceptably is read and discarded before answering, so a client that
    sends one still gets its answer. At most 65536 bytes, within **10 s
    in total** from the end of the head, however steadily it arrives. A
    body that ends early or misses that deadline gets no answer: the
    connection is closed and nothing is routed.
- A client that closes the connection before reading the whole answer
  (a broken pipe, or a reset or aborted connection) is logged as one
  line, `operator API: client closed the connection before the answer
  was complete (…)`, not as a traceback. Every other failure while
  handling a request keeps its full traceback in the journal.
- The Agent receiver keeps its own listener and routes.

## Responses

All bodies carry `"api_version": "1"`. Timestamps are UTC,
`YYYY-MM-DDTHH:MM:SSZ`. A value that is unknown is `null`, never omitted
or guessed. Responses have `Cache-Control: no-store`.

Errors:

```json
{"api_version": "1", "error": {"code": "not_found", "message": "Agent not found."}}
```

| Status | `code` | When |
|---|---|---|
| 400 | `invalid_request` | Malformed ID, limit, cursor or condition; unknown or repeated parameter. Limits are ASCII digits only; a cursor's fields must have the list's types |
| 400 | `invalid_request` | Body framing refused: any `Transfer-Encoding` (even empty), more than one `Content-Length`, or a `Content-Length` that is not made of ASCII digits (letters, signs, spaces inside, non-ASCII digits). Answered at once, without reading the body; the connection is closed, so a client still sending may see a connection error |
| 404 | `not_found` | Unknown Agent, incident or domain, or no such endpoint |
| 403 | `forbidden` | A write whose caller's user ID the kernel did not give |
| 405 | `method_not_allowed` | Any method but GET, except POST to an incident's `acknowledge`, `close` or `silence` action, or to the domain setup preview (`Allow: GET`) |
| 409 | `stale_revision`, `incident_recovered`, `incident_closed` | Acknowledge, close or silence: the incident changed since it was read, has recovered (acknowledge or silence), or is closed (acknowledge, or close with another reason). The current `revision` is returned beside `error` |
| 415 | `unsupported_media_type` | A write body that is not `application/json` |
| 413 | `invalid_request` | A write body over its action's limit (acknowledge 1024 bytes, close 2048 bytes), or a `Content-Length` over 65536, or written with more than five digits even when its value is small (`000002`; one to five digits such as `00002` are read normally). Answered and closed the same way |
| 414 | `invalid_request` | Request target too long |
| 503 | `busy` | Acknowledge or close: the alert engine held its lock for more than 5 s; try again |
| 503 | `state_unavailable` | Master state the answer needs exists but cannot be read: the state directory, the registry, an Agent's record or results, the alerting incidents or their history. Never reported as empty lists or as 404 |

A directory that does not exist yet (nothing recorded) is empty, and a
file removed while it is being read (a rotated log, an incident moved
to history) is skipped. A directory or file that exists but cannot be
read is 503.

**Registry records fail closed.** A record at a valid Agent ID that
cannot be read, is not JSON or is not a JSON object makes the fleet
list and that Agent's detail 503 (the message names the Agent ID), so
an enrolled server never disappears from an apparently complete view.
Files whose names are not canonical Agent IDs (temporary files, the
lock) are ignored, and an Agent with no record is 404. In incident
lists the host name is only a label: a damaged record leaves it `null`
there. Other damaged files (a result snapshot, a change-log line, an
incident) are skipped.

## Pagination

Lists return `next_cursor` (`null` on the last page). Pass it back as
`cursor` with the same parameters. `limit` is 1–500, default 100. The
cursor encodes the position in the list's fixed order, so pages do not
repeat or skip entries that existed before the first page was read.

## Endpoints

### `GET /api/v1/operator/agents?limit=&cursor=`

Every enrolled Agent, ordered by host name (case-insensitive), then ID.

| Field | Meaning |
|---|---|
| `agent_id` | UUID |
| `hostname`, `agent_version` | As last reported; `null` if not known |
| `liveness` | `online`, `stale`, `offline`, `never_seen` (enrolled, no heartbeat yet) or `unknown` |
| `last_seen` | Last heartbeat; `null` for `never_seen` |
| `enrolled_at` | Enrollment time |
| `highest_severity` | `OK`, `WARNING` or `CRITICAL` over `problems` |
| `problems` | `[{component, severity}]` from the latest results, plus `liveness` CRITICAL when offline |

### `GET /api/v1/operator/agents/{agent_id}?changes=`

The summary above, plus:

- `components`: each component's latest result, with `status`,
  `observed_at` (the Agent's measurement time), `delivery` (`live` or
  `delayed`) and `metrics` (strings);
- `recent_changes`: the newest status changes, newest first (`changes`
  1–100, default 20), with `component`, `previous_status`, `new_status`,
  `observed_at`, `recorded_at`, `delivery` and, for services, `items`.

### `GET /api/v1/operator/incidents?condition=&limit=&cursor=`

Incidents newest first (by when the condition started). `condition` is
`active` (default), `recovered` (recently recovered, still held by the
alert engine) or `all` (also the archived history, about 90 days).

| Field | Meaning |
|---|---|
| `incident_id` | 32 lowercase hex characters |
| `revision` | Changes whenever the incident changes (first 16 hex digits of the SHA-256 of its record); acknowledge requires it |
| `agent_id`, `hostname` | `master` / `Master` for the receiver check |
| `component`, `item` | For example `services` and `cron`; `item` is `null` otherwise |
| `severity`, `peak_severity` | Current and highest in this occurrence |
| `summary` | Short text, for example `disk / at 93%` |
| `condition` | `active` or `recovered` (the problem itself) |
| `condition_since`, `recovered_at` | When it started; when it recovered (`null` while active) |
| `lifecycle` | `open`, `acknowledged` or `closed` (the operator's handling; `closed` takes precedence, and acknowledgement metadata is kept) |
| `acknowledged_at`, `acknowledged_by` | When and by whom (`{"uid", "user"}`, `user` may be `null`) the current episode was acknowledged; `null` when not acknowledged, or for an acknowledgement recorded before these fields existed |
| `closed_at`, `closed_by`, `close_reason` | When, by whom (`{"uid", "user"}`) and why the occurrence was closed; `null` when not closed |
| `silenced_until` | End of a notification silence covering this server (or every server) in `alerts/silences.json`, or `null` |
| `incident_silence` | This occurrence's own silence while it is in force on an active occurrence: `{"until", "muted_at", "muted_by": {"uid", "user"}, "reason", "minutes"}` (UTC times); `null` when there is none, it has expired, the occurrence has recovered, or its stored fields are not well formed |
| `notified`, `reported_late`, `flapping` | Alerting state |
| `source` | `current` or `history` |

Condition, lifecycle and silence are separate: closing or silencing an
incident does not hide a problem that is still active on the server. A closed active
incident stays in `condition=active` reads, and Agents keep their active
problems.

### `GET /api/v1/operator/incidents/{incident_id}`

The fields above plus `timeline`: what the alerting state records about
this occurrence (`first_started`, `condition_started`,
`severity_changed`, `recovered`), oldest first.

### `POST /api/v1/operator/incidents/{incident_id}/acknowledge`

Body: exactly `{"revision": "<16 lowercase hex>"}` as
`application/json` (optionally `charset=utf-8`), at most 1024 bytes,
framed and time-limited like every request body. No query string.

- **Who:** anyone who can connect to the socket (root and the
  `infraguard-operator` group). The actor is the user ID the kernel gives
  for the connection (`SO_PEERCRED`) and its user name, both derived
  by the server; the request cannot name an actor. Without a user ID:
  403.
- **Serialized with the alert engine:** the action opens the engine's
  existing `alerts/run.lock` read-only (never creating or replacing it),
  locks it exclusively, waiting at most 5 s (503 `busy` after that), and
  re-reads the incident and compares the revision under that lock. It
  holds the lock through the write and the audit append. A missing lock
  or unreadable state is 503 `state_unavailable`.
- **Outcomes, checked in this order:**

| Case | Answer |
|---|---|
| The engine's last save is not complete (`alerts/commit.json` waits; see "Saving a run" below) | 503 `state_unavailable`: try again after the next engine run (30 s) |
| Not among open incidents (unknown, or archived) | 404 `not_found` |
| Record present but unreadable | 503 `state_unavailable` |
| Closed | 409 `incident_closed` with the current `revision` |
| Recovered (still held in open storage) | 409 `incident_recovered` |
| Already acknowledged in this episode | 200, `changed: false`: the original `acknowledged_at`/`acknowledged_by`, the current `revision`, `audit: "not_written"`. Nothing is rewritten, whatever revision was sent |
| Revision differs | 409 `stale_revision` with the current `revision`. Never retried automatically: read the incident again |
| Otherwise | 200, `changed: true`, the new `revision`, `acknowledged_at`, `acknowledged_by`, `audit`, `commit` |

- **Durability:** the record is replaced atomically (a temporary file
  in the same directory, flushed, then renamed) and its directory is
  synced: `commit: "durable"`, or `"uncertain"` when the rename happened
  but the directory sync failed (logged). A failure before the rename is
  503 and leaves the record unchanged.
- **Audit:** the incident record is the authority for the current
  acknowledgement. One event is then appended to
  `alerts/audit/operator-actions.jsonl` (action, incident ID, UID, user,
  UTC time, revisions before and after) and synced: `audit: "recorded"`,
  or `"incomplete"` (logged as ERROR) when that fails after the commit.
- **Episodes:** an acknowledgement stops reminders for the current
  episode only. When the engine reopens the incident (the problem comes
  back within 30 minutes), the new episode starts unacknowledged; the
  audit log keeps the earlier event.

### `POST /api/v1/operator/incidents/{incident_id}/close`

Body: exactly `{"revision": "<16 lowercase hex>", "reason": "<text>"}`
as `application/json` (optionally `charset=utf-8`), at most **2048
bytes** (acknowledge stays at 1024), framed and time-limited like every
request body. No query string. Who may call, the lock, the revision
check, durability and `busy`/`state_unavailable` are as for
acknowledge.

- **Reason:** a string that passes Python's `str.isprintable()` before
  trimming (no control, format, line or paragraph separator, surrogate,
  private-use or unassigned code point, and no space other than the
  ordinary space), trimmed of spaces at both ends only (case, internal
  spaces and Unicode form are kept), then 1 to 160 code points; otherwise
  400. 160 code points always fit in 2048 bytes, even as escaped astral
  characters. **The reason is stored in the incident record and the
  operator audit log: never put credentials or secrets in it.**
- **Eligible:** active and recovered incidents still in open storage,
  acknowledged or not.
- **Outcomes, checked in this order:**

| Case | Answer |
|---|---|
| The engine's last save is not complete (`alerts/commit.json` waits; see "Saving a run" below) | 503 `state_unavailable`: try again after the next engine run (30 s) |
| Not among open incidents (unknown, or archived) | 404 `not_found` |
| Record present but unreadable | 503 `state_unavailable` |
| Already closed with the same (trimmed) reason | 200, `changed: false`: the original closure, the current `condition`, `lifecycle` and `revision`, `audit: "not_written"`. Nothing is rewritten, whatever revision was sent |
| Already closed with another reason | 409 `incident_closed` with the current `revision` |
| Revision differs | 409 `stale_revision` with the current `revision` |
| Otherwise | 200, `changed: true`, the new `revision`, `condition`, `lifecycle: "closed"`, `closed_at`, `closed_by`, `close_reason`, `audit`, `commit` |

After any conflict or an uncertain outcome, read the incident again; a
new write is a new operator decision.

- **Audit:** one event for a committed close: action `close`, incident
  ID, UID, user, UTC time, revisions before and after, the normalized
  reason, the lifecycle before the close and the condition at close.
  Conflicts, duplicates and failures before the commit append nothing.
  Diagnostics (the journal) never contain the reason.
- **What the engine does with a closed occurrence:**
  - While the problem lasts it keeps the same ID and closure through
    ongoing results and severity changes. Periodic reminders stop; the
    first alert, escalation, flapping and stable notices, the recovery
    notice and queued deliveries follow the usual policy.
  - It recovers as usual, and is archived to the incident history as
    usual, closure included.
  - It never reopens. A problem observed after its recovery starts a
    **new incident with a new ID**, even inside the 30-minute reopen
    window. "After" means a later second than the recovery, or the same
    second, not delayed, and read after the recovery (input is read in
    the order it arrived and never applied twice: see "Input order" and
    "Saving a run" below). An older result, or a delayed one in the same
    second, belongs to the closed occurrence and is dropped.
- **For every incident** (closed or not): an OK, or the removal of a
  monitored item, older than the incident's `changed_at` does not end an
  open incident; the same second does, in applied order. When several
  records share a key, the open one that started last is current; else
  the one that recovered last (ties by ID).
- **Known limit:** after a closed occurrence has been archived (about 30
  minutes after recovery), the engine no longer knows it. A delayed
  result from before that recovery, arriving later, then opens a new
  incident with its old observation time. Bounded per-key retention is
  deferred.
- **Input order.** Observation times have 1-second resolution, so a
  result in the same second as a recovery is placed by when it was read.
  The receiver keeps that equal to when it arrived: a change record goes
  to the newest day file in `diagnostics/<agent>/changes/` when the
  Master clock is behind it (stepped back across UTC midnight), never to
  an older one, so the files read in name order give arrival order. The
  Agent event log is one file renamed on rotation; the rest of a rotated
  file is read before the current one.
  - A file is identified by what is read from the one descriptor the
    engine opened: device, inode, and a SHA-256 of its first complete
    line (the first 64 KiB if longer), which never changes in an
    append-only file. A renamed file keeps its identity; a new file
    that reuses a freed inode is another file. The cursor
    (`alerts/cursor.json`) stores that identity with its offset, so it
    never seeks into a replacement; a file whose first line is
    incomplete is read in a later run.
  - *Limits:* change records written by an earlier receiver during a
    clock step back, and first read in the same run, keep name order.
    After a clock that ran ahead (days or more) is corrected, records
    gather in the newest file until the clock reaches its date. A cursor
    entry from an earlier release (inode and offset only) is matched by
    inode once, then rewritten with the full identity. Two files with
    byte-identical first lines on a reused inode count as one.
- **Saving a run.** One input line can change two incidents (end one
  occurrence, start the next), and a run also writes notifications,
  removes handled domain files, and moves the engine state and the
  cursor. All of it is saved as one unit:
  1. One commit record, `alerts/commit.json`, with the final content of
     every changed incident, the notification files, the files to
     remove, the state and the cursor, written and synced (file and
     directory) before anything else.
  2. Then those files, each atomically; each directory written, and
     every directory above it up to `alerts/` (a channel's outbox may
     have just been created), is synced.
  3. Then the record is removed, and `alerts/` is synced again: only
     then is the removal durable. Until it is, a power loss could bring
     the record back, and the next run would overwrite whatever happened
     in between with that older save.

  A run stopped before step 1 completes saved nothing from this run, and
  its lines are simply read again next time. A run stopped after it is
  completed by the next run before that run reads anything; writing the
  same content again is harmless. So an input line is never applied
  twice, and two incidents changed by one line are never half saved. A
  run that changes no incident, notification or file writes the state
  and the cursor directly.
  - *While a record waits* (at most until the next engine run, 30 s,
    after a crash): acknowledge and close answer 503 `state_unavailable`
    first, because the files may not show that run yet and the engine
    would overwrite a change made now. Reads show the state before that
    run.
  - *A removed record is made durable before anything acts on it.* The
    engine stops a run whose final sync fails, before delivery; every
    run syncs `alerts/` before it reads or sends anything; and an
    acknowledge or close syncs `alerts/` under the engine lock before it
    writes, answering 503 `state_unavailable` if that fails. An invalid
    record, or a sync that keeps failing, keeps writes unavailable until
    it is fixed.
  - *An unreadable record*, or one this release did not write (checked
    entry by entry: every incident field the engine reads, every cursor
    entry and outbox file; nothing is applied otherwise), stops
    every engine run with an ERROR (`Unreadable commit.json`) and reads
    no input: applying part of it, or ignoring it, could lose what that
    run changed. Check it and move it aside; the heartbeat to the outside
    monitor stops meanwhile.

### `POST /api/v1/operator/incidents/{incident_id}/silence`

Holds back this occurrence's notifications for a bounded time. Body:
exactly `{"revision": "<16 lowercase hex>", "reason": "<text>",
"minutes": <integer>}` as `application/json`, at most **2048 bytes**,
framed and time-limited like every request body. No query string. Who
may call, the lock, the pending-save fence, the revision check,
durability and `busy`/`state_unavailable` are as for close.

- **Reason:** as for close (printable, trimmed, 1 to 160 code points;
  stored in the record and the audit log: never put credentials in it).
- **Minutes:** a JSON integer from 5 to 1440 (24 hours); a bool, a float,
  a string or anything outside the range is 400. The silence runs from
  the server's time when the action is applied, under the lock, until
  that time plus the minutes (UTC).
- **Eligible:** an active occurrence, acknowledged or not, **closed or
  not**. A recovered one is refused.
- **Outcomes, checked in this order:**

| Case | Answer |
|---|---|
| The engine's last save is not complete, or its removal cannot be made durable | 503 `state_unavailable` |
| Not among open incidents (unknown, or archived) | 404 `not_found` |
| Record present but unreadable | 503 `state_unavailable` |
| Recovered | 409 `incident_recovered` with the current `revision` |
| A silence in force with the same (trimmed) reason and minutes | 200, `changed: false`: the original `incident_silence` (actor, time, expiry), the current `revision`, `audit: "not_written"`. Nothing is rewritten, whatever revision was sent. An expired silence never counts |
| Revision differs | 409 `stale_revision` with the current `revision` |
| Otherwise | 200, `changed: true`: `incident_id`, the new `revision`, `incident_silence`, `audit`, `commit` |

A different reason or duration replaces the silence (from the server's
time again) and needs the current revision. There is no endpoint to end
a silence early in this version; it ends at its expiry. Nothing is ever
retried automatically.

- **Stored** in the incident record: `mute_until`, `muted_at` (epoch
  seconds), `muted_by` (`{"uid", "user"}`), `mute_reason`,
  `mute_minutes`. The view, the action and the engine apply one rule
  (`operator_view.mute_of`): a silence is in force only when all five are
  as the action writes them (a UID from 0 to 2^32-1 with a string or
  `null` user; a printable, trimmed reason of 1 to 160 characters), the
  minutes are 5 to 1440, the expiry equals the start plus the minutes,
  the start is not later than now and the expiry is later than now. Both
  times are therefore within 24 hours of now. Anything else (an extreme,
  non-finite or future time included) counts as no silence: alerts are
  sent, reads show `incident_silence: null`, and a new silence is not a
  duplicate and reports `previous_until: null`.
- **Audit:** one event for a committed silence: action `silence`,
  incident ID, UID, user, UTC time, revisions before and after, the
  normalized reason, the minutes, the expiry of the silence in force
  before (`previous_until`, `null` if none) and the new expiry
  (`until`). Conflicts, duplicates and failures before the commit append
  nothing; diagnostics never contain the reason.
- **What the engine does:** while the silence is in force, every event
  it generates for this occurrence is held back: the opening, an
  escalation, reminders, a flapping or stable notice, the recovery
  notice, and the reported-late and "already over" notices.
  - An opening not sent yet goes out after the expiry by the usual
    rules, if the problem is still active. No other held-back event is
    sent later, and there is no summary at the end.
  - Notifications already queued are still delivered; domain, Master and
    other servers' notifications are not affected; Agent and wildcard
    silences (`alerts/silences.json`) keep their meaning, and either one
    holds a notification back.
  - A reopening of the same occurrence (back within 30 minutes) clears
    the silence after the flapping notice that reopening may raise,
    like an acknowledgement; a new occurrence (a fresh ID, for example
    after a closed recovery) starts without one.

### Domains

Domain monitoring reads ([domain monitoring on the Master](domain-master.md#read-routes)).
They are answered by the domain bridge through its Bash backend, which
owns the domain rules, at the server's clock. State that exists but
cannot be read, at any level, is 503, never an empty list or 404.

Under the installed service (Master 0.4.6), a domain read:
- holds the domain lock shared, so it never sees a write half done. A
  write in progress delays it; one that holds the lock more than 5 s
  gives 503. The lock file is opened read-only, and reads need no write
  access to the state;
- runs the backend in its own process group with a scratch directory of
  its own (inside the service's private `/tmp`). Both are cleaned up
  whatever happens; after 10 s every process of that call is stopped and
  the answer is 503, as when the scratch directory cannot be created;
- answers an empty list (or 404) when nothing has been published yet,
  and 503 for domain state found without its lock file;
- does not affect the other routes: after a domain 503, fleet and
  incident reads answer normally.

The CLI waits 15 s, longer than the backend's 10 s, which is longer than
the lock's 5 s, so a client always gets the server's answer.

#### `GET /api/v1/operator/domains?limit=&cursor=`

Every monitored domain, ordered by name; `limit` and `cursor` as above.

| Field | Meaning |
|---|---|
| `domain` | Lowercase `.com` name |
| `primary` | Primary HTTPS: `status` (`UP`, `DEGRADED`, `DOWN`), `reason`, `slot`, `last_success_slot`, `consecutive_failed`; `null` before the first HTTPS result |
| `freshness` | `fresh`, `stale` (the probe missed its next three slots plus 2 minutes), `awaiting` or `unknown` |
| `endpoint_issues` | `[{check, endpoint, target, outcome, reason}]`: every result that is not `PASS` or `OBSERVED`, except the primary HTTPS check itself |
| `last_observation` | `{slot, received_at, probe_label}` of the newest check |
| `open_incidents` | `[{incident_id, check, severity, since_slot, summary}]`, in the order availability, certificate, registration; `[]` when none. `check` is `availability`, `certificate` or `registration`; `severity` is `WARNING` or `CRITICAL` (availability is always `CRITICAL`) |

#### `GET /api/v1/operator/domains/{domain}`

The row above, plus `endpoints`, `primary_endpoint`; `checks` (each with
`slot`, `received_at`, `probe_label`, `config_revision`, `freshness`,
`next_due` and its `observations` as the probe reported them); `expiry`
(`certificate` and `registration`: `outcome`, `expires_at`,
`days_remaining`, `checked_at`); and `incidents` with `open` and the
newest 10 `recent`, each with `incident_id`, `domain`, `check`,
`condition`, `severity`, `peak_severity`, `expires_at` and
`days_remaining` (`null` for availability), `probe_id`, `probe_label`, `since_slot`, `opened_at`,
`recovered_slot`, `recovered_at`, `summary`, `evidence` (`slot`,
`reason`) and `timeline` (`event`: `opened`, `severity_changed` or
`recovered`, with `slot`, `recorded_at`, `detail`).

Domain incidents are not in `GET /incidents` yet, and acknowledge, close
and silence act on alert-engine incidents only; domain incidents are not
covered by them yet.

#### `POST /api/v1/operator/domains/setup/preview`

Validate a domain setup draft and preview the next runs for its enabled checks. See the [domain setup API contract](domain-setup-api.md) for request limits, response details, and packaging.

## What is never returned

Raw registry records (the Agent's public key, enrollment fields),
alerting settings (the bot token), file paths, and anything not listed
above. Every projection names its fields explicitly.

## Command line

```bash
infraguard-operator agents [--limit N] [--cursor C] [--json]
infraguard-operator agent AGENT_ID [--changes N] [--json]
infraguard-operator incidents [--condition active|recovered|all] [--limit N] [--cursor C] [--json]
infraguard-operator incident INCIDENT_ID [--json]
infraguard-operator domains [--limit N] [--cursor C] [--json]
infraguard-operator domain DOMAIN [--json]
infraguard-operator acknowledge INCIDENT_ID --revision REVISION [--json]
infraguard-operator close INCIDENT_ID --revision REVISION --reason TEXT [--json]
infraguard-operator silence INCIDENT_ID --revision REVISION --minutes N --reason TEXT [--json]
```

`acknowledge`, `close` and `silence` need the revision `incident
INCIDENT_ID` shows. On a conflict they exit 1 and name the current
revision; they never retry. `close` and `silence` send their body as
UTF-8 JSON; `silence` sends the minutes as a JSON integer.

`--json` prints the API's answer unchanged (tested for parity). Exit
status: 0 success, 1 the API returned an error, 2 usage, 3 the API could
not be reached.

## Installed service (Master 0.4.5 and later)

| Item | Value |
|---|---|
| Unit | `infraguard-operator.service`, enabled and started by the installer after the receiver |
| Runs as | user `infraguard-master` (owner of the state files), primary group `infraguard-operator` |
| Socket | `/run/infraguard-operator/operator.sock`, `infraguard-master:infraguard-operator` 0660, in a runtime directory that systemd creates at start (0750) and removes at stop |
| Lock | `/run/infraguard-operator/operator.sock.lock` |
| Command | `/usr/bin/infraguard-operator` (for operator accounts, so in every user's `PATH`) |
| Group | `infraguard-operator`, created empty by the installer only when missing. Installs and upgrades never change its membership, and a rolled-back installation keeps it, like the Master account. Removing it (and deciding what happens to its members) belongs to the future uninstaller |
| Sandbox | the whole file system read-only (`ProtectSystem=strict`) except the runtime directory and the two directories acknowledge writes, `alerts/incidents/open` and `alerts/audit` (`ReadWritePaths=`); Unix sockets only (`RestrictAddressFamilies=AF_UNIX`); no home directories, devices or new privileges |
| Write paths | provisioned by the installer as `infraguard-master` (never as root, never following a link), with `alerts/run.lock` created only when missing. For a state directory other than `/var/lib/infraguard-master`, the drop-in `infraguard-operator.service.d/state-paths.conf` resets the write paths to that directory's two; it is backed up and restored with the unit on rollback |

Give an account access, then log in again (group membership is read at
login):

```bash
sudo usermod -aG infraguard-operator <user>
```

The installer checks the service at the end of every install and
upgrade: the socket must appear within 10 s, owned by
`infraguard-operator` with mode 0660, and `infraguard-operator agents`
must get an answer. Otherwise the installation rolls back. The receiver
does not depend on this service: if it stops, Agents still report and
alerts are still sent.

## Not in this slice

- Ending a silence early, and writing Agent or wildcard silences
  (`alerts/silences.json`, which this service cannot write).
- Per-key memory of archived closed occurrences (see the known limit of
  close).
- Removing the group: there is no uninstaller yet; the uninstaller will own that policy.

## Server onboarding sessions

The local operator socket exposes `POST /api/v1/operator/onboarding/sessions`,
`GET /api/v1/operator/onboarding/sessions/<session_id>`, and
`POST /api/v1/operator/onboarding/sessions/<session_id>/cancel`. Create accepts
exactly `os` (`ubuntu`, `debian`, or `almalinux`), `time_sync`
(`chrony` or `existing`), and boolean `replace`. Request bodies are limited to
1024 bytes. A live session yields `409 session_active`; replacement requires
`replace: true` and is refused once the session is claimed. Cancellation accepts
`{}` and is idempotent for a cancelled session; claimed sessions cannot be cancelled.
New sessions and status responses use the OS family. Earlier version-specific
values are accepted for compatibility with existing clients and sessions.

A successful create returns its token once, together with a verified installation
command. GET never returns the token. The token is a bearer credential: compare
the Agent ID, hostname, and key fingerprint shown by the installer and session
before trusting the enrollment. Session progress and current fleet liveness are
separate. Enrollment requires TLS, including when a migration HTTP listener is on.

The installer creates `/etc/infraguard-master/onboarding.conf` with disabled
settings and preserves existing files on upgrade. Keep this public configuration
as a regular file owned by `root:root` with mode `0644` in the Master configuration
directory (mode `0750`). This lets the operator service read the settings without
joining the Master group, which can read the receiver TLS key and alerting credentials.
The operator service uses this default configuration path for onboarding. The file contains exactly
`AGENT_ENDPOINT` (HTTPS), `AGENT_PACKAGE_URL`, `AGENT_VERSION`,
`AGENT_ARCHIVE_SHA256`, `AGENT_BOOTSTRAP_SHA256`, and `AGENT_MASTER_PIN_SHA256`,
one `KEY=value` per line. The pin is the base64-encoded SHA-256 of the Master
certificate public key. Before running the command, the owner must provision
the trusted Master CA certificate on the Agent at
`/etc/infraguard-bootstrap/master-ca.pem` through a trusted channel.
The two SHA-256 values are lowercase hex. Missing or invalid configuration returns
`503 onboarding_not_configured`. The command verifies the bootstrap and archive
before running them; its token is entered separately on the Agent terminal.
The local CLI exposes `onboarding-create`, `onboarding`, and `onboarding-cancel`.

## Telegram settings (panel setup)

Backend for setting up, rotating, enabling and testing the Telegram channel
from the panel. The UI follows this contract; the CLI (`infraguard-alerts
setup`, `test`, `status`) is unchanged and writes the same `alerting.conf`.

```
GET  /api/v1/operator/alerting/telegram
POST /api/v1/operator/alerting/telegram/credentials  {revision, bot_token, chat_id, master_name?}
POST /api/v1/operator/alerting/telegram/enabled      {revision, enabled, acknowledge_backlog?}
POST /api/v1/operator/alerting/telegram/test         {revision}
POST /api/v1/operator/alerting/telegram/clear        {revision}
```

**Who writes what.** `alerting.conf` stays `root:infraguard-master 0640`.
The operator API service (no network, cannot write `/etc`) never touches it.
It asks a root helper (`alert_config_helper.py`, started per request by
`infraguard-alerts-config.socket`, owned by `infraguard-master`, mode 0600)
that validates and writes through `alert_config.save()` (temporary file,
fsync, rename) under a lock. The panel account cannot connect to that socket.

**Revision.** `revision` is the number of credential changes
(`ALERT_CREDENTIAL_REVISION`; a file without the key is 0; the panel helper and `infraguard-alerts setup` both add 1 under one
lock, see "Changing the credentials" in alerting.md). A change must name
the revision it saw: another one is `409 stale_revision` with the current
number. Saving or clearing credentials adds 1; enabling or disabling does not.

**Write-only credentials.** The bot token goes from the request to the helper
and nowhere else: it is not echoed, logged, audited, stored in any state file,
or part of an error. Answers show the state (`unset`, `configured`,
`unavailable`), the revision, `enabled` and the chat ID masked (`***1234`).
The gateway rebuilds every answer from allowlisted fields.

**Save sends nothing** and does not change `enabled`. Rotation while enabled
keeps it enabled. When credentials change, the engine forgets a refusal earned
with the old token and queued alerts go out at once (instead of after their
hourly retry).

**Enabling.** The engine announces every open problem that was never notified
(that is what a newly enabled channel does, bounded by the 20-notice burst
summary). `enabled: true` is therefore refused with `409 backlog_unacknowledged`
and the count in `backlog` until `acknowledge_backlog` is `true`.

**Test.** `POST .../test` queues one test in `alerts/tests/`; the alert engine
sends it on its next run (within 30 s) with the credentials it loaded, also
while the channel is disabled, so the order can be: save, test, enable.
- fixed message text, one live test (`409 test_pending`), 60 s between
  requests (`429 test_too_soon`, `retry_after`), 10 minutes to expiry, at most
  3 attempts, credential errors fail at once, newest 20 records or 7 days kept;
- bound to the credential revision it was requested for: if the credentials
  changed since, it ends `superseded` and is never sent; a test never reaches a
  chat or bot it was not requested for;
- states `queued`, `sent`, `failed` (with a redacted code from the engine's
  failure codes), `expired`, `superseded`.

Every change appends an audit line (`telegram_credentials`, `telegram_enabled`,
`telegram_disabled`, `telegram_clear`, `telegram_test`) with the actor from the
socket peer's user ID, the revision and the test ID, never a secret.

### Panel UI (Notifications view)

The Notifications view carries a "Telegram settings" card (`telegram-settings.js`, `telegram-client.js`) that uses
the routes above. It is the only place in the panel that takes a token.
- **Write-only form.** The token goes in a password field and is cleared from the field before the request is
  awaited. It is sent once in the POST body, with the panel's session, Origin and CSRF checks, and never shown,
  announced, stored or put in a URL. After a failed save the token is cleared and must be entered again.
- **Messages.** Every message is chosen from a code. No text from the server is displayed, and answers are
  validated against the gateway's exact shapes.
- **Save and rotate** send no message and leave alerts as they were.
- **Enable** first asks without acknowledgement. If open problems were never sent, the card shows an inline
  confirmation with their number ("Enable and announce" or "Cancel") and only then repeats the request with
  `acknowledge_backlog: true`. Disable needs no confirmation.
- **Test** is an explicit button. The card then polls every 5 s (at most 3 minutes) and shows the redacted state:
  queued, sent, failed (a fixed wording for the code), expired, or superseded ("nothing was sent").
- Removing credentials (`/clear`) exists in the backend but has no control yet.
