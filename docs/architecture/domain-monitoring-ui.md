# Domain monitoring operator flow

Complete the current local setup first. The Node.js frontend transition is deferred to deployment preparation. See the [frontend transition handover](node-frontend-handover.md) for the current baseline and Claude assignment.

Domains is a top-level area in the InfraGuard Web UI. The rollout follows the [Web UI roadmap](../11-roadmap.md). The view stage covers finding problems and examining evidence. The management stage adds configuration and incident actions. Both stages use the same Master API as the operator CLI. Use the Domains page as the shared entry point for monitoring and adding domains, with search and **Add domain** above the list. Saving a domain returns to the list with its new row ready to open. The pilot uses one local probe. Multi-location screens, filters, and tests are deferred.

## Screen map

```mermaid
flowchart LR
    home["InfraGuard navigation"] --> list["Domains fleet"]
    list --> detail["Domain overview"]
    detail --> checks["Checks and observation history"]
    detail --> incidents["Domain incidents"]
    incidents --> evidence["Incident detail and timeline"]
    evidence --> checks
    list --> addDomain["Add domain"]
    detail --> settings["Domain settings"]
    addDomain --> schedules["Per-check schedules"]
    schedules --> notifications["Optional bot"]
    notifications --> review["Review and save"]
    review --> pending["Awaiting first observation"]
    settings --> detail
    pending --> detail
```

| Screen | What the operator sees | Where they go next |
|---|---|---|
| **Domains fleet** | Search by domain. Filter by primary availability, endpoint issues, probe freshness, or upcoming expiry. The four list columns are **Domain**, **Primary HTTPS**, **Endpoint issues**, and **Last observation**. Include the local probe label in the last observation cell. Show expiry and detailed freshness on the domain overview. | Open a domain or add a domain in the management stage. |
| **Domain overview** | Domain name, primary HTTPS status, separate endpoint issues, last observation and last success, certificate and registration expiry, plus open incidents. Tabs are **Overview**, **Checks**, **Incidents**, and **Settings** when available. | Open an endpoint check, inspect an incident, or edit monitoring policy. |
| **Checks** | Rows grouped by endpoint and check type. Each shows outcome, timestamp, and a short reason. Expand for evidence such as DNS answers, expected versus actual HTTP behavior, certificate dates, or RDAP source. Show latency and outcome history when there are enough recorded samples. | Filter by check type or time window. Follow a failed observation to its incident when one exists. |
| **Incidents** | Open and recent incidents for the selected domain. The detail shows affected checks, first failure, latest evidence, and a timeline of acknowledgement, recovery, silence, or closing. | Open failed observations. In the management stage, authorized operators can acknowledge, silence, or close using the shared incident policy. |
| **Add domain / Settings** | Configured domain and primary URL, optional hostnames, expected status or content, redirect rules, cadence, and enabled optional checks. Show a review summary before saving. | Save, then open the domain overview. New domains show **Awaiting first observation** until the local probe reports. |

## Add domain setup

1. **Domain.** Enter the public hostname, confirm the generated apex HTTPS URL, and choose whether to include www.
2. **Check schedules.** Show each component’s enabled state, default frequency, and five-field cron expression. The operator can choose a preset or enter a custom expression per component. Show the scheduler timezone and next three scheduled runs before saving. The primary check stays enabled and its cadence can be changed.
3. **Notifications.** Default to **No bot**. For Telegram, select an existing bot connection, choose the destination, and decide whether to notify on recovery. A test notification is an explicit action. Keep credentials in the existing secret configuration and expose connection names and status in the UI.
4. **Review.** Show the effective target, enabled checks, schedules, timezone, next runs, and notification configuration. Preserve edits when moving backward. Save the setup together and show any validation errors on the owning step.
5. **Monitoring.** Start with **Awaiting first observation**. Once data arrives, show primary availability, local probe freshness, endpoint warnings and expiries. Each check shows its last outcome, last run, next due time, and evidence. Disabled checks use an explicit **Disabled** state and have no next run.

| Check | Initial cron in scheduler timezone |
|---|---|
| DNS resolution | `* * * * *` |
| Primary HTTPS and content | `* * * * *` |
| TLS expiry | `0 * * * *` |
| HTTP redirect observation | `15 * * * *` |
| Mail and delegation DNS | `30 * * * *` |
| Registration expiry | `0 9 * * *` |

Use one local cron dispatcher with a fixed command. Store the client’s per-domain, per-check cron expressions as configuration data. The Python bridge validates schedule expressions, timezone, and permissions and previews upcoming slots using the same schedule rules as dispatch. Bash owns check enablement, execution, and result state. The dispatcher claims only due slots, deduplicates by domain and check slot, and avoids overlapping the same check. Treat missing slots according to the saved schedule, including irregular cron expressions. HTTPS validates TLS and resolves the hostname during each request even when the separately scheduled diagnostic checks have a different cadence.

### Pilot view

For `vivekshyamm.com`, the fleet row reads **Primary HTTPS up** and **www TLS issue**. The detail page shows the last apex result, the independent `www` hostname mismatch, and registration expiry. The operator can open **Checks → www HTTPS** to see the TLS error and that HTTP was blocked. Plain HTTP stays **Observed** while redirect enforcement is off. Display **Local probe** so the scope of the observation is clear.

## Layer responsibilities and request flow

| Layer | Owns | Interface |
|---|---|---|
| **Web UI** | Navigation, filters, detail views, permission-aware controls, and presentation of loading, empty, and error states. | Calls the Master operator API using the signed-in operator’s session. |
| **Python bridge** | Operator authorization, probe authentication, schema validation, bounded calls to fixed Bash commands, HTTP responses, and delivery through the existing Telegram client. | Sends versioned JSON to Bash over standard input and accepts structured JSON on standard output. Logs command diagnostics separately. |
| **Bash backend** | Target configuration, scheduled check execution on probes, normalized observations, domain state, incident rules, and durable operation results on the Master. | Accepts typed operation inputs and returns status, evidence, and errors. All operator clients use the same domain rules. |

```mermaid
sequenceDiagram
    participant U as Operator Web UI
    participant P as Python Master bridge
    participant M as Bash Master backend
    participant B as Bash local probe
    U->>P: Request domain overview
    P->>M: Read status and current incidents
    M-->>P: Latest observations and effective status
    P-->>U: Render domain overview
    B->>P: Submit observation via probe transport
    P->>M: Apply validated observation
    M-->>P: Persisted outcome and any notification work
    U->>P: Refresh domain overview
    P->>M: Read status and current incidents
    M-->>P: Updated state and evidence
    P-->>U: Display updated result
```

### Proposed operator API

Paths below are design proposals. Probe ingestion uses its own authenticated write route.

| UI operation | Python bridge route | Bash backend operation |
|---|---|---|
| List and filter domains | `GET /api/v1/domains` | Query current domain summaries. |
| Open a domain | `GET /api/v1/domains/{id}` | Read current state, freshness, issues, and expiry. |
| Inspect check history | `GET /api/v1/domains/{id}/checks` | Read evidence and bounded history by check and time. |
| Inspect incidents | `GET /api/v1/domains/{id}/incidents` | Read incident summaries, evidence references, and timeline. |
| Add or update a domain | `POST /api/v1/domains` or `PATCH /api/v1/domains/{id}` | Validate policy, save configuration, and increment its version. |
| Acknowledge, close, or silence | Shared Master incident action routes | Apply the action and record the operator, time, and outcome. |
| Receive an observation | `POST /api/v1/domain-results` | Deduplicate by probe, check, and slot, then persist and evaluate policy. |

## End-to-end operator journeys

**Investigate a failure.** Open **Domains**, select a domain with an issue, and open the affected check. The UI shows the failing stage, expected and actual values, and observation time. The Bash backend opens an availability incident after three consecutive failed slots from the local probe. Python returns the resulting incident and delivers any queued notification. The Web UI shows recovery as a timeline event when a newer check succeeds. An operator can then close the incident according to the shared Master policy.

**Investigate a missing probe.** Open the domain overview from the fleet view and look for **Local probe · Stale**. After three missed scheduled intervals, the Bash backend marks the check stale. The UI keeps the last known outcome and timestamp visible.

**Add or edit monitoring.** In the management stage, the operator enters configuration and reviews the effective checks before saving. Python checks permissions and validates the payload. Bash validates domain policy and persists the versioned configuration. The local probe reads the saved configuration on its next scheduled run. Expose the saved version and the version last used by a probe so operators can see when a change has taken effect.

### UI states and rollout

- **Awaiting first observation** means an assigned check has yet to report. **Stale** means a previously reporting check missed its freshness threshold.
- **Up**, **Degraded**, and **Down** describe primary availability. An optional check can have its own issue while the apex remains up. Use text labels as well as status colors.
- **Blocked** records that a prerequisite failed. **Observed** records behavior for a check whose assertion is disabled. **Unknown** covers unavailable data, such as an RDAP response without an expiry date.
- If the API is unavailable, show a retry state and label any retained values with their original timestamp. Keep this distinct from probe freshness.
- **View milestone** ships the fleet, domain detail, checks, and incident views for the pilot. **Management milestone** adds configuration, authenticated actions, and audit history. **Scale milestone** adds server-side filters and pagination, then history rollups as observations grow.

See the [deployment and scaling architecture](domain-monitoring.md) for probe scheduling, storage, and the rollout from the local watcher.
