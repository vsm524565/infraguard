# InfraGuard domain monitoring handover

Complete the current local setup first. The Node.js frontend transition is deferred to deployment preparation. See the [frontend transition handover](node-frontend-handover.md) for the current baseline and Claude assignment.

## Scope

Deliver public-domain monitoring for `vivekshyamm.com` and `www.vivekshyamm.com` from one local machine. Use the InfraGuard **Bash backend → Python bridge → Web UI** architecture. The apex HTTPS check drives availability. A www TLS failure, redirect observation, or registration warning is reported separately.

Multi-location tests, cloud deployment, Ansible, Docker, and central scheduling are deferred. The existing InfraGuard roadmap puts the Master operator API and CLI before the Web UI. The domain pilot should follow that order.

## Start in Claude Code

Open Claude Code in the existing InfraGuard checkout and give it this prompt.

> Continue the InfraGuard domain-monitoring workstream in this checkout. Read this handover, the linked architecture and operator flow, and inspect the local watcher and combined Domains prototype. Start with implementation step 1. Define a versioned observation contract, implement the run-once Bash probe, and verify its behavior against local fixtures and the Python reference. Report the changed files, checks run, and remaining integration work.
>
> The approved scope is one local probe for vivekshyamm.com and its optional www hostname. Keep the Bash backend, Python bridge, and Web UI responsibilities from the design. The eventual Domains page combines search, Add domain, and the four-column monitoring list. The client controls each check’s schedule, with InfraGuard defaults and optional Telegram notification configuration. Keep cloud, multi-location, Ansible, Docker, and central scheduling deferred.
>
> Inspect git status first. The design and prototype are in the working tree. Preserve unrelated Master panel and roadmap work, local logs, and review artifacts. Start with local test fixtures. Leave crontab installation, live incident actions, and Telegram sends for the integration stage.

## What exists

| Deliverable | State |
|---|---|
| [Local Python watcher](../../domain-monitor/watch.py) | Runs now. It is the behavior reference for the Bash implementation. |
| [Architecture](domain-monitoring.md) | Current watcher, target integration, operating policy, and local capacity testing. |
| [Operator design flow](domain-monitoring-ui.md) | Screens, navigation, proposed API operations, and operator journeys. |
| [Combined Domains prototype](../../work/domain-setup-flow.html) | Searchable monitoring list, domain setup, per-check cron overrides, optional bot, and detail view. Uses sample data and session-only state. |
| [Observation contract, version 1](domain-observation-contract.md) and [validator](../../master/domain_contract.py) | Defined (25 November). The Master bridge validates every submission with it. |
| [Run-once Bash probe](../../domain-monitor/domain-probe.sh) | Implemented (25 November). Matches `watch.py` on 11 fixture scenarios and a live run. |
| [Dispatcher, schedules and spool](domain-dispatch.md) | Implemented (25 November). Per-check cron schedules in the configured timezone, one probe run per domain and slot, a bounded spool, and a submitter interface for step 2. Step 1 is complete apart from installing the crontab entry, which belongs to the integration stage. |
| [Fixture test](../../tests/test_domain_probe.py), [dispatcher test](../../tests/test_domain_dispatch.py) and [parity tool](../../domain-monitor/parity.py) | `python3 -m unittest tests.test_domain_probe tests.test_domain_dispatch` runs offline. The probe fixtures run in a private network namespace. `./domain-monitor/parity.py --live` compares the two programs against the real site. |
| [Master ingestion, storage and incidents](domain-master.md) | Implemented (25 November). Signed probe submissions to `POST /api/v1/domain-results`, the Bash backend with deduplication, late data, availability incidents and freshness, and read functions in the operator API's shape. Notifications are queued, not sent. |
| [Integration](domain-master.md#notifications) | Built (26 November). Domain notifications go through the existing Telegram outbox. `install-probe.sh` sets up the probe host with its cron entry. The [lab test plan](domain-lab-test.md) is ready to run. |
| [Operator API and CLI](operator-api.md#domains) | Built (27 November). `GET /api/v1/operator/domains` and `/domains/{domain}` on the operator socket, `infraguard-operator domains` and `domain DOMAIN`. Implementation step 3. |
| Operator socket routes, CLI, and Web UI | Proposed. The read routes are mounted once the operator API is merged. |

From the repository root, run the baseline with Python 3, `dig`, `curl`, and outbound network access.

```bash
./domain-monitor/watch.py --once --marker 'Vivek Shyam' | python3 -m json.tool
```

On the recorded pilot run, apex HTTPS returned 200, www TLS failed hostname validation, and HTTP returned 200 without redirecting. Apex TLS expiry was 12 February 2027 and registry expiry was 26 October 2027. These are sample observations. Run the baseline again to get current values. Redirect assertions remain opt-in.

## Implementation sequence

1. **Bash probe.** Define the versioned observation contract and implement a run-once Bash entry point. Match the Python prototype’s DNS, TLS, HTTP, content and registration behavior. Add the local schedule and a bounded spool for failed submissions.
2. **Python bridge and Bash Master backend.** Add authenticated domain ingestion and read-only operator routes. Validate inputs before calling fixed Bash entry points. Deduplicate observations by probe, check, and scheduled slot. Store observations, latest state, and incident transitions. Carry notification work to the existing Telegram delivery path.
3. **Operator API and CLI.** Verify domain summary, check details, freshness, and the incident timeline against the watcher’s evidence. Provide a consistent read path for the CLI and the eventual Web UI.
4. **Web UI view stage.** Place Domains alongside Servers and Incidents. Implement the Domains list, domain overview, Checks, and domain incident history. Display the local probe and timestamp. Add the domain setup wizard, client-owned per-check cron schedules, optional bot configuration, and audited writes in the management stage.
5. **Optional local capacity test.** Use simulated targets with representative responses and timeouts. Measure CPU, memory, response bytes, schedule delay, timeouts, and storage growth before adjusting concurrency.

## Acceptance checks

| Scenario | Expected result |
|---|---|
| Apex serves the expected page while www TLS fails | Apex shows Up. The www issue appears with hostname-mismatch evidence. |
| Three consecutive failed primary slots | One availability incident opens, with failed check evidence and notification work. |
| A newer primary slot succeeds | Latest availability returns to Up and recovery appears on the incident timeline. |
| Probe misses three scheduled intervals | Probe shows Stale with the last known outcome and timestamp preserved. |
| Same slot arrives twice or an older observation arrives late | Replays do not duplicate incident transitions. Old data cannot replace current status. |
| Operator API is unavailable | The UI shows a retry state distinct from stale probe observations. |
| Registration lookup cannot provide expiry | Registration shows Unknown with the last lookup time. Primary availability remains independent. |

Use simulated failure and recovery responses to verify the incident lifecycle without changing the live website. Existing workspace logs and documentation review artifacts are outside the implementation inputs.
