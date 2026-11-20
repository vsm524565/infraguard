# Delayed Diagnostic Results (finding 10)

Status: agreed design (Option C), November 18, 2026. Master side in
Master 0.3.10; Agent side in Agent 0.3.11 (`agent/pending.sh`).

## Problem

Each heartbeat and diagnostic result is signed and sent once. If the
Master cannot be reached, the message is dropped. The Master also rejects
any message more than 5 minutes old (`MAX_CLOCK_SKEW = 300` in
`master/receiver.py`); that window is its replay protection.

So a state change that happens and clears while the Master is down is
never seen: a disk that is CRITICAL from 03:10 to 03:30 during a Master
outage leaves no trace.

## Decision

- **Heartbeats are never resent.** A heartbeat means "this Agent can
  reach the Master now"; a late one says nothing about the past and
  could mark the Agent online for the wrong reason. Losing them during
  an outage is correct.
- **Diagnostic results that change a component's status are kept and
  sent after recovery.** OK results that repeat the previous status are
  not kept: the next cycle supersedes them, and replaying them would
  turn a Master restart into a flood of messages nobody needs.

Options not taken: documenting the loss as deliberate (loses exactly the
events alerting needs), and keeping every result (replaces replay
protection for all messages, needs a 24-hour duplicate scan, and a
recovery burst of about 30,000 messages for 500 Agents after one hour).

## Replay protection: a sequence number instead of the age window

Keeping a message for later only works if the Master can accept an old
message without accepting a captured copy of it. The age window cannot
do that, so diagnostics get a per-Agent sequence number.

- Every diagnostic message carries `sequence`, an integer **inside the
  signed canonical form**. Changing or removing it breaks the signature.
- The Agent sets `sequence = max(last_sequence + 1, current time in
  milliseconds)` and saves it before signing. The time part keeps the
  sequence increasing if the saved value is lost (for example after a
  reinstall that keeps the Agent's key); the saved part keeps it
  increasing if the clock steps back.
- The Master stores the highest sequence it has stored in
  `diagnostics/<agent-id>/sequence`, next to that Agent's results, and
  accepts a diagnostic only if its sequence is greater (HTTP 409
  otherwise). A captured message, delayed or not, has a sequence the
  Master has already passed and is rejected. The file is written after
  the result, so a failure in between cannot store a result twice. A
  damaged file is a storage error (HTTP 500), so the Agent keeps the
  result rather than losing it.
- A retry of a message the Master already stored (the reply was lost)
  is recognised by its message ID, as today, and answered as a
  duplicate rather than an error.
- Diagnostics that carry a sequence use protocol version 2, which
  adds the sequence after the timestamp in the signed canonical form:
  `2|diagnostic_result|<message_id>|<agent_id>|<timestamp>|<sequence>|<component>|...`.
  Heartbeats stay on protocol 1. Protocol 1 diagnostics keep today's
  rules, also after an Agent has sent protocol 2 ones, so Agents can be
  upgraded one at a time and rolled back.

With the sequence in place, age only bounds how late a result may be:

| Message age at the Master | Accepted when |
|---|---|
| Up to 5 minutes | Signature valid and sequence newer (normal delivery) |
| 5 minutes to 24 hours | Same checks; the Master marks it **delayed** |
| Over 24 hours, or over 5 minutes in the future | Rejected |

The Master decides "delayed" from the message's own signed timestamp,
so the Agent resends the stored message byte for byte; nothing is
re-signed.

## Agent

- **What is kept:** a result whose delivery failed because the Master
  could not be reached (connection error, timeout, or HTTP 5xx), and
  whose status differs from the last status the Agent recorded for that
  component (including changes to and from UNKNOWN). A 4xx reply means
  the Master rejected the message itself, so it is not kept.
  This needs `transport/http.sh` to report the HTTP code: today
  `curl --fail` returns exit 22 for both 4xx and 5xx.
- **Last status per component** is saved on every result, delivered or
  not, so "changed" is judged against what the Agent last saw.
- **Where:** one signed message per file under
  `/var/lib/infraguard/pending/` (directory 0700, files 0600 through
  the service's `UMask=0077`), owned by the infraguard user. Files are
  written to a temporary name and renamed, so a crash
  never leaves half a message.
- **Limits:** at most 100 messages and 24 hours. When full, the oldest is
  dropped, and one WARN line says how many were dropped. Messages older
  than 24 hours are deleted without sending.
- **Sending:** at the start of each diagnostic cycle, before the new
  results, kept messages are sent oldest first.
  - Delivered or answered as a duplicate: deleted.
  - Rejected with 4xx: deleted, one WARN line with the reason.
  - Master still unreachable: stop and try again next cycle.
  - Sending old results before new ones keeps the sequence order the
    Master requires.
- **Logging:** one INFO line when kept results are delivered
  ("Delivered N delayed result(s) from HH:MM–HH:MM"), on top of the
  existing outage start and recovery lines.

## Master

- Signature, then sequence, then age, as in the table above.
- A delayed result goes into history and the change log with its real
  result time, and the stored record gets `"delivery": "delayed"` and
  the time it was received.
- It updates the component's latest snapshot only if it is newer than
  the snapshot there, so a late result never hides a newer one. Because
  the Agent sends oldest first and before the current cycle, change
  records still come out in the right order. A result older than the
  latest snapshot (not expected; for example after an Agent clock step)
  goes to history only: its predecessor is unknown, so no change is
  recorded for it.
- History stays keyed by the hour the Master received the message, so
  retention (24 hours of history, 7 days of changes) is unchanged.

## Order of releases

1. **Master first** (0.3.10): accepts the new protocol version and
   sequence, stores delayed results. Old Agents keep working unchanged.
2. **Agent second** (0.3.11): sequence numbers, the pending directory,
   sending kept results on recovery.

An Agent 0.3.11 sending to an older Master is refused with HTTP 400.
The Master has no endpoint that reports its version, so the Agent
installer cannot check it; the requirement is stated in the
installation guide instead, and the refusal is visible in the Agent log
(`Rejected by Master (HTTP 400)`). Heartbeats are unaffected.

Agent details settled when building 0.3.11:

- During an outage, once one result of a cycle is kept, the rest of the
  cycle queues behind it without further send attempts, so a Master
  that comes back mid-cycle never receives a newer sequence first. This
  also saves up to eight connection timeouts per cycle while the Master
  is down.
- The sequence and last statuses are written with shell builtins, so
  the normal path starts no extra process. A state directory that
  cannot be written gives one warning; the sequence still increases
  from the clock.

## Alerting

Alerts will fire on state changes. With delayed results, a Master outage
hides no change an alert would have fired on; it arrives late and is
labelled as such ("disk CRITICAL 03:10–03:30, delayed, Master was
down").

The Master cannot report its own outage. Detecting that needs a check
from outside the Master, which belongs to the alerting design.

## Tests to write

- Sequence: newer accepted, equal or older rejected, retry answered as a
  duplicate, old-protocol messages unchanged.
- Age: 4 minutes normal, 2 hours delayed, 25 hours rejected, 6 minutes
  in the future rejected.
- A delayed result older than the latest snapshot goes to history
  only and leaves the snapshot alone.
- Agent: only changed results kept; 4xx not kept; 100-message and
  24-hour limits; oldest-first sending; stop on the first failure;
  sequence still increasing after the saved value is deleted.
- Lab: stop the Master for 10 minutes, fill a disk past its threshold on
  one Agent and clear it, start the Master; the change log shows both
  changes as delayed with their real times.
