# Operator API contract (version 1)

Status: **installed as a service from Master 0.4.5** (roadmap step 2).
Reads, plus one write: **acknowledge** an incident. Close and silence
follow in their own reviewed slices. Design: "operator, security and application checks" (roadmap steps 2–4, the design notes kept outside the repository).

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
| 405 | `method_not_allowed` | Any method but GET, except POST to an incident's `acknowledge` action (`Allow: GET`) |
| 409 | `stale_revision`, `incident_recovered` | Acknowledge: the incident changed since it was read, or has recovered. The current `revision` is returned beside `error` |
| 415 | `unsupported_media_type` | A write body that is not `application/json` |
| 413 | `invalid_request` | A `Content-Length` over 65536, or written with more than five digits even when its value is small (`000002`; one to five digits such as `00002` are read normally). Answered and closed the same way |
| 414 | `invalid_request` | Request target too long |
| 503 | `busy` | Acknowledge: the alert engine held its lock for more than 5 s; try again |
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
| `lifecycle` | `open` or `acknowledged` (the operator's handling); `closed` comes with its own slice |
| `acknowledged_at`, `acknowledged_by` | When and by whom (`{"uid", "user"}`, `user` may be `null`) the current episode was acknowledged; `null` when not acknowledged, or for an acknowledgement recorded before these fields existed |
| `silenced_until` | End of a notification silence covering this server, or `null` |
| `notified`, `reported_late`, `flapping` | Alerting state |
| `source` | `current` or `history` |

Condition, lifecycle and silence are separate: closing an incident (with
writes) will not hide a problem that is still active on the server.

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
| Not among open incidents (unknown, or archived) | 404 `not_found` |
| Record present but unreadable | 503 `state_unavailable` |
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

Domain incidents are not in `GET /incidents` yet; acknowledge, close and
silence for them come with the write slice.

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
```

`acknowledge` needs the revision `incident INCIDENT_ID` shows. On a stale
revision it exits 1 and names the current one; it never retries.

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

- Close (with a reason) and silence (with a bounded expiry and a
  reason): their own slices, on the same lock, revision and audit rules
  as acknowledge.
- Removing the group: there is no uninstaller yet; the uninstaller will own that policy.
