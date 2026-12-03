# Domain notifications backend, Phase A (baseline 5fb3b3b)

Goal: save per-domain notification preferences from the panel. Phase A
only persists and reads them: nothing sends, nothing reads
`alerting.conf`, and alert delivery does not use them yet
(`runtime.integrated: false`). The add-domain save stays `notifications:
none`; preferences are set after the domain exists. `domains.json` v1 is
never written here.

Phase B (separate): `alert_engine.py` routing, `channel-status.json`
writer, `domain` field on `domain-backend.sh` notes, hold semantics for an
unreadable store. Phase C (separate): panel unit isolated from the token
file, with a test.

## Store

Directory `<domain_state_dir>/notifications/` (mode 0750, created on the
first save). In it:

| File | Mode | Content |
|---|---|---|
| `domain-notifications.json` | 0640 | the preferences |
| `notifications.lock` | 0600 | flock, `LOCK_WAIT` bounded |
| `notifications-audit.jsonl` | 0640 | durable journal (intent, committed, aborted) |

```json
{"schema": "infraguard.domain-notifications", "schema_version": 1,
 "domains": {"example.com": {"revision": 2, "mode": "telegram", "connection": "default",
                             "destination": {"kind": "chat", "chat_id": "-1001234567890"}}}}
```

- Top level exactly `schema`, `schema_version` (1), `domains` (object, at
  most 500 names matching `DOMAIN_RE`).
- Entry exactly `revision` (1..MAX_REVISION), `mode` (`none` or
  `telegram`), `connection` (`default`), `destination`: `null`,
  `{"kind": "global"}` or `{"kind": "chat", "chat_id": CHAT}`.
  `telegram` needs a non-null destination.
- `CHAT` = JSON string `^-?[1-9][0-9]{0,19}$` (a number is refused: it
  could lose precision).
- `global` is a reference to the default connection's chat. It is never
  resolved here.
- Absent file or directory: no preferences. Every domain reads as
  `inherit` (today's global domain alerting), revision 0.
- Present but unreadable, not a regular file, too large, duplicate keys,
  or any field outside this schema: `503 config_unreadable`. There is no
  fallback and the file is never overwritten.
- The full chat ID exists only in this file and in the request body. It is
  never in a response, an audit record, a log line or an exception message.
  Masked form: `***` plus the last 4 digits (`***` alone below 8 digits).

## GET /api/v1/panel/domains/<domain>/notifications

The domain is checked with `DOMAIN_RE`, and query strings are refused (400).
A domain not in `domains.json` returns 404 `domain_missing`. An unreadable
`domains.json` returns 503 `domains_unreadable`; an unreadable store returns
503 `config_unreadable`. With saving disabled: 403 `saving_disabled`.

```json
{"api_version": "...", "domain": "example.com", "revision": 2, "configured": true,
 "settings": {"mode": "telegram", "connection": "default"},
 "destination": {"kind": "chat", "masked": "***7890", "verified": false},
 "destination_configured": true,
 "capabilities": {"modes": ["none", "telegram"], "connections": ["default"],
                  "destination_actions": ["keep", "global", "replace"], "delivery_test": false},
 "runtime": {"integrated": false, "adopted_revision": null, "alerting_enabled": null,
             "delivery": "unknown"}}
```

With no saved entry: `configured: false`, `revision: 0`, mode `inherit`,
destination `{"kind": null, "masked": null, "verified": false}`.
`destination_configured` means "a destination is saved for this domain".
Whether the global chat itself is set is a runtime fact (Phase B).

## POST same path

Body exactly `{request_id, expected_revision, settings}`, at most 4096
bytes. Duplicate keys and any extra key (`actor`, `token`, ...) are
refused with 400. `settings` is exactly `{mode, connection, destination}`. The
destination is exactly one of these:

- `{"action": "keep"}`: retains the stored destination (kind and value).
- `{"action": "global"}`: stores `{"kind": "global"}`.
- `{"action": "replace", "chat_id": CHAT}`: stores the chat.

Rules: `connection` must be `default`. Mode `none` accepts only `keep`; the
stored destination is kept for a later switch back. Mode `telegram` with
`keep` and nothing stored is 422 `destination_required`. Settings errors are
422 `invalid_settings` on step `notifications`; a message never echoes a value.

Checks run in this order. Header checks are the save's: session 401,
Origin/Sec-Fetch-Site 403, CSRF 403, disabled 403, then path, framing,
size and media type.

1. Validate the body and settings, before any lock.
2. Take the setup lock (`domain-setup.lock`, shared with create and
   update), then the notifications lock. The order is always setup, then
   notifications. Each wait is bounded (busy 503 with Retry-After). An
   open setup intent is resolved first, as for create.
3. Resolve an open notifications intent: committed if the store's hash
   matches and its directory syncs, aborted if not, pending if the sync
   fails.
4. Replay first. A request ID found in the setup journal is
   `request_reused` (409). An earlier terminal notifications record for
   the ID is reused only when op, domain, actor, from_revision and digest
   all match: committed gives `duplicate` (200, revision from the record),
   aborted lets the request run again. Anything else is `request_reused`.
5. The domain must be in `domains.json`: else 404 `domain_missing`, or 503
   `domains_unreadable`.
6. Read the store (503 `config_unreadable`).
7. The domain's revision (absent = 0) must equal `expected_revision`: else
   409 `stale_revision` with `current_revision`.
8. Apply the destination action (422 `destination_required`).
9. No-op: the resulting mode, connection and destination equal the stored
   entry. Gives 422 `no_changes`; nothing is written or journaled.
10. `revision_exhausted` (503) at MAX_REVISION; a store over 256 KiB is 422
    `store_full`.
11. Write a 0640 temporary file, re-parse it with the store loader, append
    the intent, replace the file and sync the directory, append committed.
    Gives `saved` (200). A failed replace gives `pending` (202).

Other domains' entries are kept exactly as parsed; only this domain's
entry changes. Its revision is incremented.

Retry binding: `op: "notifications.set"`. The digest is the SHA-256 of
canonical `{"op", "domain", "settings"}` as submitted (with the full chat
ID).

Audit record: `{v, event, at, op, request_id, actor, domain, digest,
from_revision, to_revision, config_sha256, before, after}`. `before` and
`after` are `{mode, destination: {kind, masked}}`. The GET takes no lock: both files are only ever
replaced whole. The actor is
`{user: session user, uid: null, via: "panel"}` and never comes from the
body.

The POST response is the save's shape (`domain_writes.answer`):
`{api_version, save: {status, saved, code, message, errors, domain,
revision, current_revision, audit}, error?}`. An exception gives 500
`notifications_failed`. Log line: `domain notifications <status> for
<domain> by <user>`.

## Ownership (Phase A)

| Path | Change |
|---|---|
| `master/domain_notifications.py` | new: store, validation, read, set |
| `master/panel/domain_notifications_api.py` | new: header checks, body parse, GET/POST |
| `master/panel/app.py` | routing only |
| `master/domain_setup_save.py` | `_open_journal(state_dir, name=JOURNAL_FILE)` only |
| `tests/test_domain_notifications.py` | new |
| `tests/test_panel_domain_notifications.py` | new |
| `docs/GAPS.md` | Low items |

## Flagged contradictions and decisions

1. **Store path.** The contract named `/var/lib/infraguard-master/notifications/`.
   Phase A derives `<domain_state_dir>/notifications/`, because app.py may
   only change routing (no new config key). Phase C packaging must
   confirm the path and grant the alerts service group read access.
2. **`destination_configured`.** It cannot reflect `alerting.conf` without
   reading it, so in Phase A it means "a destination is saved". The
   status-file field arrives in Phase B.
3. **Request-ID isolation is one-way.** Notifications refuse IDs from the
   setup journal. Create and update do not read the notifications journal
   (not owned).
4. **The digest covers the full chat ID.** A SHA-256 of a short number can
   be brute-forced. The journal (0640) sits in the same 0750 directory as
   the store that holds the value, so it exposes nothing new to its
   readers. Use a keyed digest if the journal is ever shipped elsewhere.
5. **A pending setup save blocks notification saves** (step 2), because
   domain existence is uncertain until it resolves.

## Commands

`.venv/bin/python` when present (AGENTS.md), else `python3`:

- `python3 -m unittest tests.test_domain_notifications tests.test_panel_domain_notifications tests.test_domain_setup_save tests.test_domain_setup_update tests.test_panel_domain_save tests.test_panel_domain_edit < /dev/null`
- `python3 -m unittest discover -s tests -p 'test_*.py' < /dev/null`

## Runtime B1 (alert engine)

`master/alert_domain_routing.py`, with small hooks in `master/alert_engine.py`.
`domain-backend.sh` is unchanged: its notes have carried `domain` since Master 0.4.3.

**Store path.** `domain_notifications.resolve_store_dir(MASTER_STATE_DIR)`:
`$INFRAGUARD_DOMAIN_NOTIFICATIONS_DIR` (absolute, normalized), else
`<MASTER_STATE_DIR>/domain-setup/notifications`, the panel's store when its
`domain_state_dir` is `<MASTER_STATE_DIR>/domain-setup`.

**Per run.** The engine reads the store once, as `absent`, `ok` or
`unreadable`. Unreadable covers a permission error, an invalid override
and a corrupt file. Domain notes are then handled in this order:

1. Hold (nothing is read or removed): no channel (`alerting_disabled`),
   a `*` silence (`silenced`), or an unreadable store
   (`preferences_unreadable`). The ERROR is logged when the store becomes
   unreadable, and an INFO line when it is readable again.
2. A note whose `domain` is present but invalid is unreadable: ERROR,
   then removed, as before.
3. A note without `domain` (legacy) goes to the global chat, with a WARN.
   The domain is never taken from the text.
4. No entry, or destination `global`: `outbox/telegram`, unchanged,
   including the burst summary.
5. Mode `none`: not queued. The note is removed in the run's commit, with
   an INFO line.
6. Destination `chat`: `outbox/telegram-routes`, with
   `data.route = {"kind": "chat", "chat_id"}`. These entries are never
   summarized.

**Bound routes.** An entry's route is fixed by its commit record.
Recovery, retries and later preference changes never re-route an entry
already in the outbox. A `telegram-routes` entry must carry a valid route,
and no other entry may (`valid_outbox_entry`). An older engine never reads
`telegram-routes`, so after a downgrade routed entries wait; they are
never sent to the global chat.

**Delivery.** Routed entries go after the global queue, oldest first per
destination, within the same 20 s budget. A failing or backing-off
destination waits; others go on. Failure state is kept in `state.json`
under `routes[sha256(chat_id)[:16]]` with the masked ID, and is forgotten
once nothing is queued for it.

**Status.** `alerts/channel-status.json` (0600, atomic) is written at the
end of every completed run:

```json
{"schema": "infraguard.alert-channel-status", "schema_version": 1,
 "generated_at": 1795000300, "run_interval_seconds": 30,
 "alerting_enabled": true, "channels": ["telegram"],
 "global": {"destination_configured": true, "masked": "***0301", "delivery": "ok",
            "reason": null, "failing_since": null, "queued": 0},
 "routes": [{"masked": "***6667", "queued": 2, "delivery": "config_error",
             "reason": "bad_request", "failing_since": 1795000000}],
 "preferences": {"state": "ok", "hold": null, "held_notes": 0,
                 "adopted": {"example.com": 4}, "suppressed": 1, "legacy": 0}}
```

- `delivery` is one of `ok`, `failing`, `config_error` or `disabled`.
  `reason` is the failure code of a refusal that retrying cannot fix
  (`chat_migrated`, `bad_request`, `unauthorized`, `forbidden`,
  `not_found`, `refused`), or null.
- `adopted` lists the revisions this run routed with. It is empty while
  notes are held.
- A run skipped by the lock does not refresh the status. Readers judge
  freshness from `generated_at` and treat an old file as stale (B2).

**Secrets.** Full chat IDs exist only in the restricted `alerts/` outbox
and commit record (0600 files, 0750 directories) and in the store. Logs and the status file carry `***` plus the last 4 digits.

**Telegram failures (review round 1).** Telegram's error text can name
chats: the original one, or a migrated group's new ID. It is never logged,
saved or shown, for the global queue as well as routed chats. A failure is
reduced to a code (`alert_engine.failure`): `unreachable`, `rate_limited`,
`server_error`, `chat_migrated`, `bad_request`, `unauthorized`, `forbidden`,
`not_found` or `refused`. The code and the HTTP status are logged, and
`config_error` in `state.json` holds the code. A migrated chat's new ID
appears only masked in the hint. A raw description that an earlier version
left in `state.json` is replaced with `refused` as soon as it is loaded,
before any commit record or `state.json` is written. A recovered commit
record is scrubbed, and rewritten if anything changed, before it is
applied. Delivery scrubs again as a second guard (review round 2).

**Commands (B1).**

- `python3 -m unittest tests.test_alert_domain_routing tests.test_alerting tests.test_domain_alerting tests.test_domain_notifications tests.test_panel_domain_notifications tests.test_domain_setup_save tests.test_domain_setup_update tests.test_panel_domain_save tests.test_panel_domain_edit < /dev/null`
- `bash tests/test_master_alerting_install.sh`
- `python3 -m unittest discover -s tests -p 'test_*.py' < /dev/null`
