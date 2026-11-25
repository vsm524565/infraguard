# Domain monitoring

InfraGuard domain monitoring measures public reachability from a probe location. The pilot runs on one local machine and covers `vivekshyamm.com` and `www.vivekshyamm.com`. The apex HTTPS homepage determines primary availability. The `www` certificate, redirects, registration, and mail DNS have separate results and policies.

The [implementation handover](domain-monitoring-handover.md) records what exists, the build sequence, and pilot acceptance checks.

## Current local Python prototype

```mermaid
flowchart LR
    operator["Operator"] --> watcher["Local Python watcher"]
    watcher --> dns["DNS resolver"]
    watcher --> site["Apex and www web servers"]
    watcher --> rdap["Verisign registration lookup"]
    watcher --> output["JSON lines on standard output"]
    output -->|Optional tee| history["Local JSONL file"]
```

Run from the repository root with Python 3, `dig`, and `curl`.

```bash
./domain-monitor/watch.py --once | python3 -m json.tool
./domain-monitor/watch.py --marker 'Vivek Shyam' | tee -a domain-watch.jsonl
```

The watcher resolves the hostnames each cycle and probes the returned IPs with the original TLS and HTTP hostname. It defaults to 60 seconds, uses up to eight worker threads, and refreshes successful RDAP results daily. The local JSONL file grows while `tee` is running.

| Pilot requirement | Current behavior | Target monitoring policy |
|---|---|---|
| Apex HTTPS | Requires HTTP 200 and valid TLS. Optional page marker. | Check every minute. Alert after three consecutive failed slots from the local probe and recover on a newer success. |
| DNS | Reports IPv4, IPv6, aliases, query status and timing. | Resolve on each availability check. Track total resolution failures and partial address failures separately. IPv6 is optional for this pilot. |
| TLS expiry | Reports days remaining and warns under 30 days. | Keep expiry warnings independent of availability. Use 30-day and 7-day escalation thresholds. |
| Plain HTTP and www | Reports redirects and TLS errors. Redirect assertions can be enabled individually. | Keep redirect alerts disabled until the intended redirects are confirmed. Track www separately from the apex. |
| Registration | Records registry status, expiry, source, and lookup time. | Run daily. Keep lookup errors and expiry alerts separate from availability. |
| Mail and delegation DNS | Reports NS, MX, SPF/TXT, DMARC, CAA, and DS. DKIM selectors are optional. | Run hourly and compare configured records against expected values. |
| Latency | Records connection, TLS, first-byte, and total timings. | Retain timings and establish a baseline before setting slowdown thresholds. |

The pilot found that the apex returned 200 over HTTPS, the www certificate did not cover its hostname, and HTTP returned 200 without a redirect on both names. Those are observations from the pilot run. [Local watcher](../../domain-monitor/watch.py)

## Target InfraGuard architecture

The [operator design flow](domain-monitoring-ui.md) covers navigation, screen states, API contracts, and which layer owns each action.

The integrated subproject follows InfraGuard’s **Bash backend → Python bridge → Web UI** architecture. The local Python watcher above is the reference for probe behavior and sample output. The first integration milestone implements that behavior in Bash and exposes the resulting observations through the Master bridge.

```mermaid
flowchart LR
    subgraph probeHost["Local machine"]
        timer["Timer and target configuration"] --> checks["Bash domain checks"]
        checks --> spool["Result spool"]
        spool --> submit["Python submission bridge"]
    end
    checks --> publicSite["Public DNS, HTTPS and RDAP"]
    subgraph master["InfraGuard Master"]
        api["Python bridge and Master API"]
        backend["Bash domain status and incident commands"]
        store[("Domain observations and current state")]
        api <-->|"Validated input and structured output"| backend
        backend --> store
        backend --> pending["Pending notifications"]
        pending --> telegram["Existing Telegram delivery"]
    end
    submit -->|"Authenticated observations"| api
    ui["InfraGuard Web UI"] <-->|"Status and incident API"| api
```

| Layer | Responsibility |
|---|---|
| **Bash backend** | Run DNS, TLS, HTTP, content, and registration checks using tools such as `dig`, `curl`, and `openssl`. Emit structured observations and spool results until delivery. On the Master, expose commands for applying observations, reading status, and evaluating domain incident rules. |
| **Python bridge** | Submit probe results over HTTPS. On the Master, authenticate probes, validate and normalize input, call Bash commands with structured input, and expose structured responses through the Master API. Reuse the existing Telegram delivery client for pending notifications. |
| **Web UI** | Add a **Domains** view to the InfraGuard operator UI. Show availability, per-check details and local probe freshness, certificate and registration expiry, and incidents. Read those through the Master API. Keep configuration changes for the later management stage. |

### First Master integration

1. **Move check execution into Bash under `domain-monitor/`.** Keep the local timer and target configuration. Use the Python prototype’s observed behavior as the acceptance baseline, including HTTP 200 on the apex and a separate result for www TLS. Define one versioned JSON contract for the Bash producer and Python bridge.
2. **Add domain routes to the Master bridge.** Proposed routes are `POST /api/v1/domain-results` for authenticated probe writes and `GET /api/v1/domains` and `GET /api/v1/domains/{domain_id}` for authorized operator reads. Use separate probe credentials and derive probe identity from authentication. Pass JSON to fixed Bash entry points via standard input. [Master receiver](../../master/receiver.py)
3. **Persist observations and calculate current state.** Record domain, endpoint, check, probe identity, scheduled time, observation time, receipt time, outcome, and details. Deduplicate by check, probe, and scheduled slot. Keep late results in history and update current state only from newer slots. SQLite is a candidate for the single-Master pilot if it supports atomic observation, incident, and notification writes through the Bash backend.
4. **Evaluate incidents and expose status.** Key pilot incidents by domain and check. Mark downstream stages blocked when DNS or TLS fails. Mark a check stale after three missed intervals using its own cadence. Stale probes do not count as confirmed site failures. Send pending notifications through the existing Telegram client. The Web UI’s first view shows the current result, the reason, and the last success. [Telegram client](../../master/alert_telegram.py) · [Web UI roadmap](../11-roadmap.md)

## Local rollout and capacity testing

| Step | Change | What to verify |
|---|---|---|
| 1. One domain | Run the Bash probe and the Master integration on the local machine. | Duplicate delivery is idempotent. Delayed observations cannot overwrite current state. Three failed checks open one incident. Recovery and a stopped probe produce distinct outcomes. |
| 2. Local fleet benchmark | When the pilot is stable, run a bounded pool against up to 100 simulated targets with representative response sizes and timeouts. | Measure CPU, peak memory, network bytes, check start delay, timeouts, and storage growth. |

For one probe, estimate availability jobs per second as endpoints ÷ interval in seconds. Stagger due times and use separate cadences for availability, mail DNS, and registration. Use the local benchmark to decide whether worker concurrency or retention needs adjustment.

Multiple probe locations, regional incident rules, and central scheduling are deferred. AWS or other cloud infrastructure, Ansible, and Docker are outside the local pilot scope.

The first implementation milestone is a Domains entry for `vivekshyamm.com` in the InfraGuard Web UI with a current observation, one incident and recovery through Telegram, and a separate stale state when the probe stops. The diagrams above distinguish the local watcher that runs today from the proposed Master integration.
