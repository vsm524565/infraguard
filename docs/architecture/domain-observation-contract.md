# Domain observation contract, version 1

The Bash domain probe ([`domain-monitor/domain-probe.sh`](../../domain-monitor/domain-probe.sh)) writes one JSON document per run. The Python bridge validates the same document before it calls the Master backend. The validator lives in [`master/domain_contract.py`](../../master/domain_contract.py). Producer and consumer change together. A breaking change gets a new `schema_version`.

The probe reports facts. Primary availability, incidents, staleness, and notifications are worked out on the Master from these facts. The probe never decides them.

## Envelope

| Field | Type | Meaning |
|---|---|---|
| `schema` | string | Always `infraguard.domain-observations`. |
| `schema_version` | integer | `1`. A consumer rejects versions it does not know. |
| `producer` | object | `name` (`infraguard-domain-probe`) and `version` of the probe script. |
| `probe_label` | string | Display label, default `local`. Informational only. The Master derives probe identity from the probe's credentials, not from this field. |
| `config_revision` | integer or null | Revision of the saved domain configuration the dispatcher used for this run, so operators can see when a change has taken effect. Null when the probe runs by hand. |
| `domain` | string | Registered `.com` name, lowercase, no trailing dot. |
| `primary_endpoint` | string | Hostname whose `https` result drives availability. Always the domain itself in version 1. |
| `endpoints` | array of string | Hostnames covered by this run: the domain, plus `www.<domain>` unless `--no-www`. |
| `slot` | string | Scheduled minute this run belongs to, `YYYY-MM-DDTHH:MM:00Z`. Part of the deduplication key. |
| `started_at`, `finished_at` | string | When the run started and finished, UTC, `YYYY-MM-DDTHH:MM:SSZ`. |
| `checks` | array of string | The checks that were asked for, in canonical order. |
| `next_slots` | object or null | For each check in `checks`, up to three later slots in which the schedule runs it again, oldest first. The dispatcher fills it from the same schedule rules it dispatches with. The Master marks a check stale once the third has passed without a newer observation, so it needs no copy of the schedule. Null when the probe runs by hand: staleness is then unknown. |
| `observations` | array | One entry per check result, described below. At most 64. |

## Observation

| Field | Type | Meaning |
|---|---|---|
| `check` | string | One of the six check names below. |
| `endpoint` | string | Hostname the result is about. For `mail_dns` and `registration` it is the domain. |
| `target` | string or null | IP address the result is about for per-address checks. Null for whole-host results, including a host with no addresses. |
| `outcome` | string | `PASS`, `WARNING`, `FAIL`, `BLOCKED`, `OBSERVED`, or `UNKNOWN`. |
| `reason` | string | One short human sentence. Not for parsing. |
| `observed_at` | string | When this result was taken, UTC. |
| `evidence` | object | Check-specific facts listed below. |

**Deduplication key:** authenticated probe identity, `domain`, `check`, `endpoint`, `target`, `slot`. A replay of the same key changes nothing. A key with an older `slot` than the current state goes to history only.

### Outcomes

| Outcome | Meaning |
|---|---|
| `PASS` | The check's assertion held. |
| `WARNING` | It held, with a warning: expiry under 30 days, or some DNS queries failed while addresses still resolved. |
| `FAIL` | The assertion did not hold, or the check could not reach the target. |
| `BLOCKED` | A prerequisite failed: no address from DNS, or TLS validation failed before HTTP. |
| `OBSERVED` | Recorded behaviour for a check with no assertion turned on, such as plain HTTP without a redirect rule. |
| `UNKNOWN` | Data was not available: a failed RDAP lookup, an RDAP answer without an expiry date, or a DNS query with no reply. |

## Checks

The names match the per-check schedules in the [operator flow](domain-monitoring-ui.md#add-domain-setup).

| `check` | Rows per run | Evidence | Outcome rule |
|---|---|---|---|
| `dns` | One per endpoint, `target` null. | `records.A`, `records.AAAA`, `records.CNAME`, each `{status, answers, elapsed_ms, error?}`. `addresses` lists the usable IPs. | `FAIL` with no IPv4 or IPv6 address. `WARNING` when addresses resolved but a query returned a status other than `NOERROR` or no reply. Otherwise `PASS`. |
| `https` | One per endpoint and address. | `url`, `code`, `redirect`, `expected_code`, `expected_redirect`, `marker_found`, `timing_ms`, `stage`, `error?`. | Primary endpoint: `PASS` on HTTP 200 and, when a marker is set, the marker in the body. www: `OBSERVED`, or with `--require-www-redirect` a redirect to `https://<domain>/`. A TLS error is `BLOCKED` with `stage: tls`. A connect or timeout error is `FAIL` with `stage: connect`. |
| `tls` | One per endpoint and address. | `protocol`, `expires_at`, `days_remaining`, `error?`. | `FAIL` when the handshake or certificate validation for the hostname fails. `WARNING` under 30 days. Otherwise `PASS`. |
| `http` | One per endpoint and address. | Same fields as `https`. | `OBSERVED`, or with `--require-http-redirect` a redirect to `https://<domain>/`. Any curl error is `FAIL`. |
| `mail_dns` | One, endpoint = domain. | `records` keyed by name then type: NS, MX, TXT, CAA, DS on the domain, TXT on `_dmarc`, TXT on each DKIM selector. | `OBSERVED` when every query returned a status. `UNKNOWN` when any got no reply. Comparing against expected records is later policy. |
| `registration` | One, endpoint = domain. | `source`, `registry_status`, `expires_at`, `days_remaining`, `error?`. | `UNKNOWN` on lookup failure or missing expiry. `WARNING` under 30 days. Otherwise `PASS`. |

When DNS returns no address for an endpoint, the `https`, `tls`, and `http` rows for that endpoint are a single `BLOCKED` row with `target: null`. The `https`, `tls`, and `http` checks resolve A and AAAA themselves in each run, so they do not depend on when `dns` last ran. One run with several checks resolves each name once.

All timestamps are UTC with a `Z` suffix and whole seconds. `elapsed_ms` and `timing_ms` values are milliseconds with one decimal.

## Relation to the Python reference

[`domain-monitor/watch.py`](../../domain-monitor/watch.py) is the behaviour reference. The fixture test runs both programs against the same local servers and compares every result. Intended differences:

| Situation | Python reference | Bash probe | Why |
|---|---|---|---|
| TCP connect to port 443 fails | `tls` `FAIL`, `https` `BLOCKED` | `tls` `FAIL`, `https` `FAIL` with `stage: connect` | A refused connection is not a TLS failure. Primary availability is the same, since both are not `PASS`. |
| Result layout | One nested document per cycle | One flat row per check, endpoint, and address | The Master deduplicates and stores per check. |
| Timestamps | Microseconds, `+00:00` | Whole seconds, `Z` | One format across InfraGuard. |
| Error text | Python `ssl` messages | `openssl` and `curl` messages | The text is evidence for people, not a parsed field. |
| `dns` and `mail_dns` outcome | Not computed | Computed as above | The Master needs an outcome per check. |
| RDAP response size | Unbounded | 1 MiB limit | Bounded input from the network. |

## Example

Trimmed from a fixture run of the pilot scenario.

```json
{
  "schema": "infraguard.domain-observations",
  "schema_version": 1,
  "producer": {"name": "infraguard-domain-probe", "version": "0.2.0"},
  "probe_label": "local",
  "config_revision": 1,
  "domain": "vivekshyamm.com",
  "primary_endpoint": "vivekshyamm.com",
  "endpoints": ["vivekshyamm.com", "www.vivekshyamm.com"],
  "slot": "2026-11-25T10:00:00Z",
  "started_at": "2026-11-25T10:00:00Z",
  "finished_at": "2026-11-25T10:00:02Z",
  "checks": ["https", "tls"],
  "next_slots": {"https": ["2026-11-25T10:01:00Z", "2026-11-25T10:02:00Z", "2026-11-25T10:03:00Z"],
                 "tls": ["2026-11-25T11:00:00Z", "2026-11-25T12:00:00Z", "2026-11-25T13:00:00Z"]},
  "observations": [
    {"check": "https", "endpoint": "vivekshyamm.com", "target": "127.0.0.1",
     "outcome": "PASS", "reason": "HTTP 200 with the expected marker",
     "observed_at": "2026-11-25T10:00:01Z",
     "evidence": {"url": "https://vivekshyamm.com/", "stage": "http", "code": 200,
                  "redirect": null, "expected_code": 200, "expected_redirect": null,
                  "marker_found": true,
                  "timing_ms": {"connect": 0.2, "appconnect": 6.1, "starttransfer": 7.0, "total": 7.1}}},
    {"check": "tls", "endpoint": "www.vivekshyamm.com", "target": "127.0.0.1",
     "outcome": "FAIL", "reason": "TLS handshake or certificate validation failed",
     "observed_at": "2026-11-25T10:00:02Z",
     "evidence": {"protocol": null, "expires_at": null, "days_remaining": null,
                  "error": "verify error:num=62:hostname mismatch"}}
  ]
}
```
