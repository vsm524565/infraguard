# Domain setup save (backend checkpoint)

[`master/domain_setup_save.py`](../../master/domain_setup_save.py) adds one new domain to the dispatcher configuration (`infraguard.domain-config` v1). It is the offline backend for the wizard's **Save**. It only creates: it never edits or removes a saved domain.

Not in this checkpoint: the HTTP route, the UI, crontab, Telegram, packaging and live paths. The caller supplies every path. Tests use temporary directories.

```python
import domain_setup_save
domain_setup_save.save(
    draft,                          # raw wizard draft, as for preview
    config_path="/etc/infraguard/domains.json",   # trusted, from the caller
    state_dir="/var/lib/infraguard/domain-setup", # trusted: lock + audit journal
    actor={"user": "alice", "uid": 1001, "via": "operator-api"},  # authenticated by the caller
    request_id="9f1c…",             # client idempotency key, 16-64 [A-Za-z0-9_-]
    expected_revision=3,            # revision the client reviewed; 0 = no file yet
    now=None)                       # epoch seconds, for tests
```

`actor` comes from the caller's authentication (socket peer UID, panel session), never from the request body. A malformed actor is a programming error (`ValueError`).

## Steps

```mermaid
flowchart TD
    draft --> preview["domain_setup.preview(draft)"]
    preview -->|errors / Telegram| invalid
    preview --> lock["flock state_dir/domain-setup.lock (≤ 5 s)"]
    lock -->|timeout| busy
    lock --> recover["Resolve an open intent"]
    recover --> dup{"request_id committed?"}
    dup -->|same draft + actor| duplicate
    dup -->|different| conflict
    dup -->|no| merge["Read file, check revision, domain, timezone; append; revision + 1"]
    merge --> temp["Temp file beside domains.json, fsync"]
    temp --> validate["domain-dispatch.sh validate --config TEMP"]
    validate -->|refused| invalid
    validate --> intent["Journal: intent (fsync)"]
    intent --> replace["os.replace + fsync directory"]
    replace --> committed["Journal: committed (fsync)"]
    committed --> saved
```

1. **Preview again.** The raw draft goes through `domain_setup.preview()`, so the save uses the same normalization and dispatcher checks as the preview. A config sent by the client is never trusted. The preview runs before the lock is taken.
2. **Lock.** `state_dir/domain-setup.lock` is held from recovery to the last journal line, so writers run one at a time. The wait is bounded (5 s, monotonic, the `operator_actions.take_lock` pattern). After that the answer is `busy`.
3. **Checks under the lock.**
   - `expected_revision` must equal the file's `revision` (0 when the file is missing or has no revision). Otherwise the answer is `conflict / stale_revision` with `current_revision`.
   - The domain must not already be in the file (`conflict / domain_exists`).
   - The timezone must match the saved one (missing means `UTC`). One zone applies to every domain in the file, so a different zone would silently reschedule the saved domains. It is refused as a `schedules` error.
4. **Merge.** Every existing top-level field (`probe_label`, `timezone`, …) and every existing domain entry (`marker`, redirects, `dkim_selectors`, checks) is kept unchanged. The new entry is appended and `revision` is increased by one, up to 999999999.
5. **Validate the exact bytes.** The merged file is written to `.domains.json.save-XXXX` in the same directory (same filesystem, so the rename is atomic). The file is synced, and its mode is the existing file's mode, or 0644 for a new file. Then `domain-dispatch.sh validate --config TEMP` runs through `domain_setup._run`: a fixed path, an argument list without a shell, its own process group, a 5 s limit and a minimal environment. Any refusal (for example `domains: at most 20`, or a problem in an existing hand-edited entry) is a `review` error, and nothing is written.
6. **Commit.** Intent → `os.replace` → directory fsync → committed (see [Audit](#audit)).

## Results

| `status` | `saved` | Meaning |
|---|---|---|
| `saved` | true | Committed and recorded. `revision` is the new revision. |
| `duplicate` | true | This `request_id` was already committed with the same normalized draft and actor. The first `revision` is returned and nothing changes. |
| `invalid` | false | `errors` per wizard step (`domain`, `schedules`, `notifications`, `review`), as for preview. |
| `conflict` | false | `code`: `stale_revision`, `domain_exists` or `request_reused`. |
| `busy` | false | Another save holds the lock. |
| `unavailable` | false | `code`: `state_unavailable`, `audit_unavailable`, `config_unreadable`, `config_unwritable` or `revision_exhausted`. Nothing was changed. |
| `pending` | false | The file may be committed, but completion is not recorded (`commit_unconfirmed`, `audit_pending`). Retry with the same `request_id`: the retry resolves the intent and answers `duplicate` or saves. `commit_unconfirmed` is also the answer to any other request while an earlier visible save cannot be synced (see [Audit](#audit)). |

The route stage maps these statuses to HTTP codes.

## Audit

`state_dir/domain-setup-audit.jsonl`: one JSON line per event, each synced before the next step. `domain-setup.lock` serializes appends. A trailing fragment from a failed append is truncated before the next append, as in `operator_actions.append_audit`.

```json
{"v":1,"event":"intent","at":"2026-11-30T10:00:00Z","request_id":"…","actor":{"user":"alice","uid":1001,"via":"operator-api"},
 "domain":"example.com","digest":"<sha256 of normalized draft>","from_revision":1,"to_revision":2,"config_sha256":"<sha256 of new file>"}
```

`committed` and `aborted` repeat the intent's fields and add `recovered` (true when written by recovery).

| Crash or failure at | Disk state | Next save's recovery | Retry with same `request_id` |
|---|---|---|---|
| intent append | old file, no intent | nothing to do | saves |
| before/at `os.replace` | old file, intent last | `aborted` (hash differs) | saves |
| directory fsync | new file (not durable), intent last | sync the directory, then `committed` if the new file survived; `aborted` if it did not | `duplicate` or saves |
| committed append | new file, intent last | sync the directory, then `committed` (hash matches) | `duplicate` |

Completion is never claimed before the configuration is durable. The `committed` line is written only after the rename and the directory sync. Recovery writes `committed` only when the bytes on disk hash to the intent's `config_sha256` **and** a fresh sync of the configuration's directory succeeds: a visible rename is not necessarily a durable one. If that sync fails, recovery appends nothing, the intent stays last, and the save answers `pending / commit_unconfirmed`. This applies to every request, not only the one that wrote the intent, so no later writer can save on top of a file a crash could still undo. Each retry repeats the sync until it succeeds. An `aborted` record needs no sync: the old file was durable already. Recovery runs at the start of every save, before any other work. Because of this, an open intent can only be the last line.

Temporary files: each save removes only its own `.domains.json.save-XXXX` (on every exit, including a refusal or an exception). It never deletes other `.domains.json.save-*` files, because another writer of the same directory could own them. A crash (power loss, `SIGKILL`) can leave an orphan. It is harmless: it is never read, and it is not named `*.json`. An administrator may delete orphans older than a few minutes when no save is running.

Expected operating-system failures are answered, not raised: the lock cannot be opened or taken (`unavailable / state_unavailable`), the configuration cannot be read or grows past 262144 bytes while being read (`unavailable / config_unreadable`; at most 262145 bytes are read), and the check's scratch directory cannot be created (`invalid`, `review`: "The configuration check is unavailable.").

The journal fails closed. If it cannot be opened, if its last line is not a record, or if recovery cannot append, the answer is `unavailable` and nothing is saved. An administrator must inspect the journal.

## Notifications: Telegram is refused

`infraguard.domain-config` v1 rejects unknown fields, and the dispatcher has no notification settings. There is nowhere to persist `notifications.channel: telegram` yet. Dropping it would save a domain that the operator believes is alerting. So a Telegram draft is `invalid` with a `notifications` error ("Telegram cannot be saved yet; choose none"). An omitted channel or `none` is saved, and no notification field is written. Persisting Telegram needs a schema decision (a v2 field, or a separate Master-side file) in a later stage.

## Known limits

- Duplicate detection reads the last 1 MiB of the journal (thousands of saves). An older `request_id` is treated as new: the save then meets the stale-revision or domain-exists check instead of saving twice.
- Recovery decides by file hash. If the file was hand-edited between a crash and the next save, the intent is recorded `aborted` even if it had landed. Hand edits should also bump `revision`, or concurrent saves cannot see them as stale.
- The preview runs outside the lock (up to 15 s), and only the lock-protected part repeats the revision check. A zone or schedule that becomes invalid on the host between preview and save is still caught by `validate`.
- The lock and journal directory must exist. The module creates the files but not the directories, and it does not chown them.

## Tests

```bash
python3 -m unittest tests.test_domain_setup_save -v
```

The tests are offline and use the real dispatcher with a fixed clock. They cover: create and merge with metadata kept, file mode, revision bump, stale and concurrent writers (two threads, one wins), the busy lock, the domain-exists and timezone refusals, invalid drafts, Telegram, request and actor shapes, dispatcher validate refusals (21 domains, a broken existing entry, timeout), the size limit, duplicates and reused request IDs, and crash seams before and after the rename, intent, committed and directory-sync failures, recovery syncing before `committed` (and repeated sync failures that keep every writer `pending` until a sync succeeds), foreign temporary files left alone, a configuration that grows after its size check, lock and scratch-directory errors, partial and corrupt journal lines, and a symlinked journal or configuration.
