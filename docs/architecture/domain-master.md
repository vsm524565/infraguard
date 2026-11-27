# Domain monitoring on the Master

Step 2 of the [domain-monitoring handover](domain-monitoring-handover.md). The probe host's spool delivers each [observation document](domain-observation-contract.md) to the Master. The Master authenticates it, validates it, stores it, and keeps current state and availability incidents. Notification work is queued, and the alert engine sends it through the existing Telegram path on its next run (every 30 s). The probe host is set up with [`install-probe.sh`](../../domain-monitor/install-probe.sh). The [lab test plan](domain-lab-test.md) verifies all of this on real machines.

```mermaid
flowchart LR
    subgraph probe["Probe host"]
        spool[("spool/")] --> submit["domain-submit.py"]
    end
    submit -->|"POST /api/v1/domain-results, Ed25519 signed"| receiver
    subgraph master["Master"]
        receiver["receiver.py"] --> bridge["domain_bridge.py: authenticate, validate"]
        bridge -->|"JSON on stdin"| backend["domain-backend.sh apply"]
        backend --> state[("domain/ state files")]
        backend --> pending[("notifications/pending/")]
        reads["operator_api.py: GET /api/v1/operator/domains"] -->|"list, show via domain_bridge"| backend
    end
    pending -->|"infraguard-alerts run"| outbox["alerts/outbox/telegram"]
```

| Layer | File | Responsibility |
|---|---|---|
| Probe submitter | [`domain-monitor/domain-submit.py`](../../domain-monitor/domain-submit.py) | Signs one document and POSTs it. Its exit code tells the spool to delete, keep or retry. |
| Receiver route | [`master/receiver.py`](../../master/receiver.py) | `POST /api/v1/domain-results`. Reads at most 256 KiB, then hands over to the bridge. |
| Python bridge | [`master/domain_bridge.py`](../../master/domain_bridge.py) | Authentication, the [contract validator](../../master/domain_contract.py), domain assignment, bounded calls to fixed Bash commands, HTTP status codes. |
| Bash backend | [`master/domain-backend.sh`](../../master/domain-backend.sh) | Deduplication, current state, history, incidents, pending notifications, read projections. |
| Probe registry | [`master/domain-probes.sh`](../../master/domain-probes.sh) | `add`, `list`, `remove`, run by the Master administrator. |

## Setting up a probe

On the probe host, create `/etc/infraguard/domain-probe.conf`:

```bash
MASTER_URL=http://MASTER:8080
PROBE_ID=local-1
```

Then create its key pair and print the public key:

```bash
sudo /path/to/domain-monitor/domain-submit.py init-key
```

Copy `domain-probe.pub` to the Master and register it for its domains:

```bash
sudo -u infraguard-master /usr/local/lib/infraguard-master/master/domain-probes.sh add local-1 --public-key domain-probe.pub --domain vivekshyamm.com
```

**Only `.com` domains are accepted in version 1.** A name must be lowercase, a single label before `.com` (1–63 letters, digits or hyphens, not starting or ending with a hyphen) and have no trailing dot: `vivekshyamm.com` is accepted; `www.vivekshyamm.com`, `example.org` and `example.co.uk` are refused. `www.<domain>` is still checked, as an endpoint of its domain. Other top-level domains need the same pattern widened, with tests, in every place that checks it: `master/domain_contract.py`, `master/domain_bridge.py`, `master/domain-backend.sh`, `master/domain-probes.sh`, `domain-monitor/domain-probe.sh`, `domain-monitor/domain-dispatch.sh`, `domain-monitor/install-probe.sh` and `domain-monitor/watch.py`.

`install-probe.sh` does all of the probe side in one step. It creates the `infraguard-probe` user, the programs in `/usr/local/lib/infraguard-domain-probe`, and the configuration and key in `/etc/infraguard-domain-probe`. It also writes the cron entry `/etc/cron.d/infraguard-domain-probe`, which runs the dispatcher every minute with the submitter set and logs through `logger -t infraguard-domain-probe`. The directories are separate from an Agent's `/etc/infraguard` and `/var/lib/infraguard`, so both can run on one machine. The manual steps above are what it automates.

## Submission and authentication

```json
{"protocol": "infraguard.domain-results/1",
 "probe_id": "local-1",
 "timestamp": "2026-11-25T10:00:21Z",
 "document": "{\"schema\": \"infraguard.domain-observations\", ...}",
 "signature": {"algorithm": "Ed25519", "value": "<base64>"}}
```

- The probe signs `infraguard.domain-results/1|PROBE_ID|TIMESTAMP|DOCUMENT` with `openssl pkeyutl -rawin`, the same method as Agent messages. The document travels as a string, so the Master verifies exactly the bytes that were signed. No secret crosses the network, which matters while the Master is still plain HTTP.
- The Master looks up `domain/probes/PROBE_ID.json` and verifies the signature with that public key. Probe identity therefore comes from the key, never from the document's `probe_label`. Unknown probes, removed probes and wrong keys all get the same 403 reply.
- The signed timestamp must be within 300 seconds of the Master clock. A document kept in the spool for hours is signed again when it is sent, so this limits replay of a captured request, not late delivery. Within the window, a replay is caught as a duplicate.
- The document must pass the contract validator (400 with up to 20 problems), and its domain must be one the probe is registered for (403).

| Reply | Submitter exit | Spool action |
|---|---|---|
| 200 `accepted`, `duplicate` or `ignored` (slot older than 48 h) | 0 | Delete |
| 400, 413 (the document itself) | 1 | Delete, log the reason |
| 408, 429, 5xx, no connection | 75 | Keep, retry next run |
| 403 (probe not registered, wrong key, domain not assigned, clock off), or a local problem: no key, bad URL | 78 | Keep, log an ERROR every run, until fixed or 24 h old |

## State and rules

Everything is under `/var/lib/infraguard-master/domain/`, written while holding `domain/lock`:

| Path | Content | Retention |
|---|---|---|
| `domains/D/current.json` | Latest rows per check, primary availability, and the deduplication index | Index entries 48 h |
| `domains/D/history/DAY.jsonl` | Every accepted check result, marked `late` when older than current state | 7 days |
| `domains/D/incidents/open/availability.json` | The open availability incident | Until recovery |
| `domains/D/incidents/open/certificate.json`, `registration.json` | The open expiry incidents | Until renewal |
| `domains/D/incidents/history/*.json` | Recovered incidents with their timeline | 90 days |
| `notifications/pending/*.json` | `{label, text, created, domain, incident_id, event}`, the fields the Telegram outbox uses | 200 newest |

- **Deduplication** is by probe, check and slot. A replayed slot changes nothing, so it cannot repeat an incident transition.
- **Late data:** a check whose slot is older than the stored one goes to history only. Current state and incident counting use only the newest slot.
- **Primary availability** uses the `watch.py` rule on the apex `https` rows. DOWN means no address passed. DEGRADED means some passed, or the apex certificate warns. UP means everything passed. When the slot has no `tls` result, the stored one is used.
- **Availability incident:** it opens after 3 consecutive DOWN primary slots, with those slots as evidence and an `opened` notification. A newer UP or DEGRADED slot recovers it, with a timeline entry and a `recovered` notification. A later failure opens a new incident. Incident IDs are `DOMAIN:availability:SINCE_EPOCH`.
- **Expiry incidents** (added 27 November) cover the apex certificate (the lowest days left over its addresses) and the domain registration, using only the newest result of the `tls` or `registration` check. With fewer than 30 days left an incident opens as WARNING, with fewer than 7 as CRITICAL, matching the probe's own WARNING outcome; each sends one `opened` message. Going from WARNING to CRITICAL adds a `severity_changed` timeline entry and one `escalated` message, at most once per incident (`peak_severity` remembers it). Dropping back a band, after a short renewal, is recorded without a message. 30 days or more recovers it with a `recovered` message ("was renewed"). A result without days left (a failed handshake, a failed lookup) changes nothing: an expired certificate that breaks HTTPS is the availability incident's case. The www certificate is not covered; it fails hostname validation in the pilot. Incident IDs are `DOMAIN:certificate:SINCE_EPOCH` and `DOMAIN:registration:SINCE_EPOCH`. Availability and expiry incidents are separate and can be open together.
- **Freshness** is worked out when state is read, not by a timer. Each check stores the next three slots the probe's schedule will run it in (`next_slots`). The check becomes `stale` 2 minutes after the third has passed without a newer result. Without `next_slots`, freshness is `unknown`. A domain's freshness follows its `https` check. The last outcome and its time stay visible while stale.
- The backend refuses slots more than 10 minutes in the future and ignores slots older than 48 hours.

Writes go in this order: history, then incident and notification, then `current.json`. After a crash, a replay finds the incident already open or already recovered and does not repeat it. Only the history line can be duplicated.

## Notifications

Each alerting run (`infraguard-alerts run`, every 30 s) reads `domain/notifications/pending/` oldest first. It queues the entries with the Agent alerts, so they share the outbox, the Master name prefix, burst summaries, retries and the 24-hour delivery limit. A file is removed only after it is written to the outbox. A run that crashes in between finds it there by ID and does not queue it twice.

- With no channel configured, or while every server is silenced (`*`), entries wait in the pending queue, which keeps at most 200. Silences for one Agent do not apply to domains.
- An entry older than 24 hours when the engine first sees it is dropped with a WARN. An unreadable one is removed with an ERROR.

## Read routes

`domain_bridge.list_domains(state_dir)` and `get_domain(state_dir, domain)` return the operator API's response shape (`api_version`, `error.code`). Each list row carries the four list columns: domain, primary HTTPS, endpoint issues, and the last observation with its probe label, plus freshness and the open incident. The detail adds every check with its evidence, freshness and next due time, certificate and registration expiry with the last lookup time, and open and recent incidents (the newest 10). Incident records are passed on field by field, so a field added to the stored record is not shown until it is added to the projection. They are mounted on the operator socket as `GET /api/v1/operator/domains` (paged like the other lists) and `GET /api/v1/operator/domains/{domain}`, and `infraguard-operator domains` and `domain DOMAIN` print them. Contract: [operator API](operator-api.md#domains).

| Case | Status |
|---|---|
| Unknown domain | 404 `not_found` |
| Malformed domain | 400 `invalid_request` |
| State cannot be read | 503 `state_unavailable`, at any level: `domain/`, `domain/domains/` or the domain's own directory. Never an empty list or a 404. This is different from a stale probe, which is a 200 with `freshness: stale`. |
| A write holds the domain lock for more than 5 s, or the backend runs past 10 s | 503 `state_unavailable` |
| Domain state present without its lock file | 503 `state_unavailable` |
| Nothing published yet (no lock, no `domains/`) | list: 200, empty; detail: 404 |

Reads (`list`, `show`) hold the domain lock shared and open it read-only, so they never see an `apply` half done and need no write access (the operator service runs with the state directory read-only). `apply` creates and takes the lock before it creates any domain state. So a store with no lock file and no `domains/` has nothing published, and reads answer an empty list or an unknown domain without scanning. A store with `domains/` but no lock was not written by this backend and gives 503; it is never read unlocked. Each read runs in its own process group with its own `TMPDIR`. The bridge removes that directory and, on a timeout, stops the whole group, so no process keeps the lock and no scratch file is left; a scratch directory that cannot be created gives 503. `apply` keeps the plain timeout: killing it part-way through its persistent writes (its `.apply.*` staging and history) is not covered by this release. The read path needs `bash`, `jq`, `flock`, `date`, `find`, `sort`, `head`, `cut`, `xargs`, `cat`, `mktemp` and `rm` (checked by `tests.test_domain_read_isolation`).

## Tests

```bash
python3 -m unittest tests.test_domain_backend tests.test_domain_bridge tests.test_operator_domains tests.test_domain_read_isolation -v
```

- `tests.test_domain_backend` covers every pilot acceptance check in the handover using synthetic documents that pass the contract.
- Run them on jq 1.7 as well as 1.8. The supported Masters ship jq 1.7.1 (Ubuntu 24.04, AlmaLinux 10), and jq 1.7 binds `as` more tightly than 1.8: a missing pair of parentheses once kept availability incidents from opening, and only a jq 1.7 run showed it.
- `tests.test_domain_bridge` runs a real receiver with real Ed25519 keys. It covers authentication failures, contract and size limits, the submitter's exit codes, probe registration and the read routes. It ends with dispatcher, spool, submitter, receiver and backend all chained together.
- `tests.test_domain_read_isolation` checks reads under the service's conditions: they wait for a writer, and a writer that holds the lock too long gives 503; they work with the state read-only and change nothing; scratch files are removed even when the backend is killed; a timeout stops every process of the call; fleet reads work after a domain failure; and the read path needs only the listed tools.
- `tests.test_operator_domains` runs a real operator server on a temporary socket over state written by the backend: parity with the bridge, paging, error codes, unreadable state at each level, the field-by-field incident projection, and the CLI (`--json` parity and readable output).

## Deferred

- Incidents for the www certificate or DNS: later policy. Expiry thresholds are fixed (`EXPIRY_WARNING_DAYS`, `EXPIRY_CRITICAL_DAYS` in the backend), not set per domain yet.
- Acknowledge, silence and close actions.
- Flapping and reopen rules like the Agent alert engine has.
- History was estimated at about 7 MB a day per domain at one result a minute. The lab measured about 2.9 MB a day for vivekshyamm.com (26–27 November, six checks with www), so about 21 MB at 7-day retention. Measure again in the capacity test (step 5).
