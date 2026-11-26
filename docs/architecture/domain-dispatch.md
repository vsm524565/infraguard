# Domain dispatcher, schedules and spool

The local probe host runs one fixed command every minute: [`domain-monitor/domain-dispatch.sh run`](../../domain-monitor/domain-dispatch.sh). It reads the domain configuration, decides which checks are due, runs [`domain-probe.sh`](../../domain-monitor/domain-probe.sh) once per domain and slot, keeps each [observation document](domain-observation-contract.md) in a bounded spool, and sends the spool when a submitter is configured. Installing the crontab entry belongs to the integration stage.

```mermaid
flowchart LR
    cron["cron, every minute"] --> run["domain-dispatch.sh run"]
    config[("domains.json")] --> run
    run --> claims[("claims/DOMAIN")]
    run --> probe["domain-probe.sh --checks … --slot …"]
    probe --> spool[("spool/")]
    spool --> submitter["Submitter (Python bridge, step 2)"]
```

| Command | What it does |
|---|---|
| `run` | Claim due slots, run the probe, keep the documents, send the spool. |
| `flush` | Send the spool only. |
| `status` | JSON: each check's schedule, last claimed slot and next run, plus spool size. |
| `validate` | Check the configuration. Exit 2 and one line per problem. |
| `next --schedule EXPR [--timezone TZ] [--count N] [--after TIME]` | JSON preview of the next runs, for the setup wizard's "next three runs". |

`--config FILE` overrides `/etc/infraguard/domains.json`. `--now TIME` sets the clock for tests. `-v` logs one line per probe run. Without it, only warnings and errors are logged.

## Configuration

[`domains.example.json`](../../domain-monitor/domains.example.json) is the pilot configuration. Bash validates it with the same code it dispatches with, so the bridge can call `validate` and `next` instead of reimplementing the rules.

| Field | Rule |
|---|---|
| `schema`, `schema_version` | `infraguard.domain-config`, `1`. |
| `revision` | Optional whole number. Passed to the probe, which records it as `config_revision`, so the UI can show when a saved change has taken effect. |
| `timezone` | Zone name with a file under `/usr/share/zoneinfo`. Default `UTC`. |
| `probe_label` | Display label. Default `local`. |
| `domains[]` | Up to 20. `domain` (lowercase `.com`), `include_www`, `marker`, `require_http_redirect`, `require_www_redirect`, `dkim_selectors`, and `checks`. |
| `checks.<name>` | `enabled` and `schedule` per check. Missing values use the defaults below. Primary `https` cannot be disabled. Unknown fields are errors. |

| Check | Default schedule |
|---|---|
| `dns`, `https` | `* * * * *` |
| `tls` | `0 * * * *` |
| `http` | `15 * * * *` |
| `mail_dns` | `30 * * * *` |
| `registration` | `0 9 * * *` |

The submitter path is not part of this file. It comes from the environment (`INFRAGUARD_DOMAIN_SUBMITTER`), because the configuration becomes editable from the Web UI and must never name a program to run.

## Schedule rules

[`schedule.sh`](../../domain-monitor/schedule.sh) is shared by dispatch and preview.

- Five numeric fields: minute, hour, day of month, month, day of week. Each field is a comma list of `*`, `N`, or `N-M`, optionally with `/STEP`. Names and `@daily` macros are rejected.
- Day of week `0` and `7` are both Sunday. When both day fields are restricted, a day matches if either matches, as in Vixie cron.
- Times are wall-clock times in the configured timezone. A local time skipped by a daylight-saving change does not run. One that occurs twice runs twice. Previews show this before saving.
- The preview looks 100 days ahead. An expression that never matches, such as `0 0 30 2 *`, returns no runs.

The test checks the Bash matcher against an independent Python brute-force matcher across 12 expressions and 3 zones, including a daylight-saving change.

## Claiming slots

- The whole run holds `dispatch.lock`, so runs never overlap. A run that finds the lock held exits, and the next run catches up. The probe and the submitter start without the lock's file descriptor, and the lock is released explicitly on exit, so a process a killed probe left behind cannot block later runs.
- Each minute is evaluated once per domain (`@through` in the claims file). A second run in the same minute, or a clock moving back, runs nothing.
- Within the last 10 minutes, the latest due slot of each check runs, and earlier ones are logged as skipped. Older slots are not run late. The Master's freshness rules show the gap instead. The warning is logged once, with a count, when the next slot is claimed.
- Checks due in the same slot run in one probe call and share DNS lookups.
- Slots are claimed before the probe starts. A crash or probe failure never repeats a slot. The failure is logged with the probe's error.
- A broken configuration stops new checks, but the spool is still sent.

## Spool and submitter

[`spool.sh`](../../domain-monitor/spool.sh) follows the Agent's [delayed results](delayed-results.md) rules.

| Limit | Default | Environment |
|---|---|---|
| Documents | 1440 (one day at one run a minute) | `INFRAGUARD_DOMAIN_SPOOL_MAX_COUNT` |
| Total size | 32 MiB | `INFRAGUARD_DOMAIN_SPOOL_MAX_BYTES` |
| Age | 24 hours since kept | `INFRAGUARD_DOMAIN_SPOOL_MAX_AGE` |
| Submit time per document | 30 seconds | `INFRAGUARD_DOMAIN_SUBMIT_TIMEOUT` |

Files are written under a temporary name and renamed. The oldest are dropped first when a limit is exceeded, and every drop is logged. Documents are sent oldest first. The submitter receives one document on standard input:

| Submitter exit | Meaning | Spool action |
|---|---|---|
| `0` | Accepted | Delete, continue. |
| `75`, or the timeout expires | Master unavailable | Stop. Keep this and the rest for the next run. |
| `78` | The submitter's own configuration is broken | Stop. Keep everything and log an ERROR every run. |
| Anything else | Refused | Delete, log the first 300 characters of standard error, continue. |

The submitter is [`domain-submit.py`](../../domain-monitor/domain-submit.py) ([Master side](domain-master.md)). Without one, documents stay in the spool within these limits.

Each probe run also gets `--next-slots` for every check it runs: the next three slots from the same schedule rules. The Master uses them to mark a check stale.

## Tests

```bash
python3 -m unittest tests.test_domain_dispatch tests.test_domain_probe -v
```

`tests.test_domain_dispatch` is offline. It uses stand-in probe and submitter scripts and a fixed clock. `tests.test_domain_probe` includes one dispatcher run with the real probe against the local fixtures.
