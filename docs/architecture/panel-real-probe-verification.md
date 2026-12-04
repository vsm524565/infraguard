# Saved configuration with the real probe (local verification)

`tests/test_panel_domain_lifecycle.py` proves the path from panel **Save** to the panel's domain read, but it uses a stand-in probe. This note covers the piece it leaves out. A configuration written by the real save backend is read by the real `domain-dispatch.sh`, which runs the real `domain-probe.sh` against local DNS, web, TLS and RDAP fixtures for all six checks. No production code changes.

```
domain_setup_save.save(draft)                 (the function the panel's Save calls,
  -> temporary etc/domains.json                with the panel's actor shape)
unshare -rnm tests/domain_probe_sandbox.py    (private user, network and mount namespace)
  domain-dispatch.sh run -v --config <that file, in place> --now <minute>   x N, one state dir
    -> domain-probe.sh -> local servers on 127.0.0.1:80/443, fake dig, fixture CA
    -> spool (no submitter)
```

Run it (the whole probe module, including the existing parity scenarios):

```
python3 -m unittest tests.test_domain_probe -v
```

## Prerequisites

`unshare -rnm` must work for an unprivileged user (unprivileged user namespaces enabled), and `ip`, `mount`, `openssl`, `jq`, `curl` and `timeout` must be on `PATH`. If any of these is missing, the whole `FixtureScenarios` class is **skipped**, not failed (`sandbox_available()`), so check the run output for `skipped`. The dispatcher also needs `flock` and GNU `date`, which the skip guard does not check: if either is missing, the tests fail. Before anything runs, the sandbox refuses to start unless loopback is the only interface.

## Scenarios

Both are in `SCENARIOS` in `tests/test_domain_probe.py` and run in the same namespace session as the parity scenarios.

| Scenario | Saved draft | Dispatcher minutes (UTC, 2026-11-25) |
|---|---|---|
| `saved_all_checks` | `{"domain": DOMAIN, "notifications": {"channel": "none"}}`. Every check is on its wizard default schedule. It is saved into an existing file at revision 41 that has one other domain. | 09:00, 09:01 (apex HTTPS answers 503), 09:15, 09:30 |
| `saved_lifecycle_draft` | The same draft that `test_panel_domain_lifecycle.py` saves (`http` and `mail_dns` disabled), into a new file | 09:15, 09:30 (when `http` and `mail_dns` would be due) |

`setUpClass` performs the saves outside the namespace and passes each file's path to the sandbox. The new `run_dispatch_sequence` runs the dispatcher on that file in place, once per listed minute, with one state directory, so claims carry over. Each run can replace the web responses for its minute. The documents each run adds to the spool are returned per run.

## What is verified

`test_saved_all_checks`

1. **Saved file:** the save answers `saved`, revision 42. The seeded domain is kept unchanged. All six checks are `enabled: true` with `domain_setup.DEFAULT_SCHEDULES`.
2. **File consumed as saved:** after all runs, the file's bytes are unchanged.
3. **Revision:** every document from every run (for both domains) has `config_revision: 42`, `probe_label: "local"`, and `slot` equal to the run's minute. Every document passes `domain_contract.validate`.
4. **Enabled schedules:** each minute produces one probe run for the domain, covering exactly the due checks: 09:00 `dns, https, tls, registration`, 09:01 `dns, https`, 09:15 `dns, https, http`, 09:30 `dns, https, mail_dns`. Across the runs, all six checks are covered, and the observation rows match each document's `checks`. `next_slots` follows the saved schedules (`tls` hourly at :00, `registration` daily at 09:00, `http` at :15, `mail_dns` at :30).
5. **Real local results:** at 09:00, apex and www DNS, apex HTTPS, both TLS rows and registration are `PASS`. www HTTPS is `OBSERVED`, HTTP 200, because no www redirect rule is saved. At 09:01, apex HTTPS is `FAIL` with code 503, so the primary status is `DOWN`. At 09:15, apex HTTPS is `PASS` with code 200 (recovered), and both `http` rows are `OBSERVED` with code 200. At 09:30, `mail_dns` is `OBSERVED`. The primary status sequence is `UP, DOWN, UP, UP`.
6. **Gap reported, not backfilled:** the 09:15 run logs `13 scheduled slot(s) since 09:01 were not run` for `dns`.
7. **Other domain:** the seeded domain runs alongside, only for its enabled `dns, https`. Its names do not resolve, so it makes no connections.

`test_saved_lifecycle_draft`

8. The saved file is at revision 1. `http` and `mail_dns` are `enabled: false` but keep their schedules (`15 * * * *`, `30 * * * *`).
9. At 09:15 and 09:30, each document has `checks: ["dns", "https"]` and `next_slots` only for those two, with **no** `http` or `mail_dns` rows. Apex HTTPS is `PASS`, and the status is `UP`.

## Reused, not duplicated

| Requirement | Already covered by |
|---|---|
| Panel Save writes the file (auth, CSRF, actor, duplicate request) | `test_panel_domain_save.py`, `test_panel_domain_lifecycle.py` |
| Revision reaches ingestion and the operator/panel read; failure, incident, recovery, staleness | `test_panel_domain_lifecycle.py` (stand-in probe) |
| Probe vs `watch.py` parity, redirects, IPv6, DNS failures, expiry warnings, marker | existing `FixtureScenarios` scenarios (unchanged) |
| Dispatcher claims, grace window, missed slots, spool limits, timezone/DST | `test_domain_dispatch.py` |
| Saved bytes pass `domain-dispatch.sh validate` | `test_domain_setup_save.py::test_saved_file_passes_the_dispatcher` |

The save here calls `domain_setup_save.save` directly with the panel's actor shape (`{"user", "uid": None, "via": "panel"}`, as `master/panel/domain_writes.py` builds it). It does not go through HTTP again. That hop is covered above.

## Not covered (skipped honestly)

- **Real probe to receiver to panel read in one chain.** Documents stay in the sandbox spool. Submission, ingestion and reads with a real probe document are not exercised here. The lifecycle test covers them with a stand-in probe whose documents have the same contract.
- **`watch.py` parity for the saved scenarios.** The dispatcher scenarios do not run `watch.py`.
- **`--marker`, redirect rules and DKIM selectors from a saved file.** The wizard draft cannot set them yet. The inline `dispatched` scenario covers a configured marker.
- **Non-UTC time zones, custom schedules and revision 2+ edits through the panel.** The save backend is create-only.
- **Failing `http` or `mail_dns` outcomes.** Without redirect rules, `http` is `OBSERVED`. Failure states for both are covered by the probe parity scenarios.
- **IPv6 for the saved scenarios.** They use IPv4 fixtures only. `dual_stack` covers IPv6 when it is available.
- No real DNS, HTTPS, RDAP, Telegram, cron, installers or live paths are used.
