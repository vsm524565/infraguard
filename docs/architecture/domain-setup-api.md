# Domain setup preview

[`master/domain_setup.py`](../../master/domain_setup.py) checks a draft from the [Add domain wizard](domain-monitoring-ui.md#add-domain-setup) before anything is saved. It normalizes the draft to an `infraguard.domain-config` v1 document and asks the [dispatcher](domain-dispatch.md) to judge it with the same rules it dispatches with. Python does not reimplement cron or timezone handling.

The preview saves nothing. It does not change a crontab, send to Telegram, or touch `/etc/infraguard` or the state directory. It is served on the operator API as [`POST /api/v1/operator/domains/setup/preview`](#operator-route). Saving, applying cron and audit belong to the management stage.

```mermaid
flowchart LR
    draft["Wizard draft (≤ 16 KiB JSON)"] --> norm["normalize()"]
    norm -->|shape errors| result
    norm --> next["domain-dispatch.sh next ×N"]
    next --> validate["domain-dispatch.sh validate --config scratch/domains.json"]
    validate --> result["Result: errors per step, config, next runs"]
```

## Draft

| Field | Default | Rule |
|---|---|---|
| `domain` | none | Required. Trimmed, lowercased, one trailing dot removed. ASCII only, at most 253 characters, a registered `.com` name. A URL or a `www.` name is refused with a hint. |
| `include_www` | `true` | `true` or `false`. Controls the `www` hostname in `target.hostnames`. |
| `timezone` | `UTC` | Zone name shape (`Area/City`, letters, digits, `_ + -`). The dispatcher confirms that the zone exists. |
| `checks.<name>` | [dispatcher defaults](domain-dispatch.md#configuration) | `enabled` (`true`/`false`) and `schedule` (one line, ≤ 100 printable characters, whitespace collapsed). `https` cannot be disabled. |
| `notifications` | `{"channel": "none"}` | See [Notifications](#notifications). |

Unknown fields are errors, and the error message names the field without echoing its value.

## Result

Every call returns the same keys:

```json
{
  "valid": true,
  "errors": {"domain": [], "schedules": [], "notifications": [], "review": []},
  "config": {"schema": "infraguard.domain-config", "schema_version": 1, "timezone": "UTC",
             "domains": [{"domain": "vivekshyamm.com", "include_www": true,
                          "checks": {"dns": {"enabled": true, "schedule": "* * * * *"}, "…": {}}}]},
  "target": {"url": "https://vivekshyamm.com/", "hostnames": ["vivekshyamm.com", "www.vivekshyamm.com"]},
  "notifications": {"channel": "none"},
  "next_runs": {"dns": [{"slot": "2026-11-30T10:01:00Z", "local": "2026-11-30 10:01 UTC"}, "…"],
                "mail_dns": []}
}
```

- `errors` is keyed by the wizard step that owns the field, so the UI can show each problem on its own step. `review` holds problems with the request itself (size, JSON, unknown top-level fields) and with the preview (timeout, unavailable or malformed dispatcher output).
- `config` lists all six checks explicitly. It has no `revision` or `probe_label`, because saving assigns those. It is `null` while a domain or schedule field is invalid.
- `next_runs` has up to three runs for each enabled check and an empty list for each disabled check. `local` is the wall-clock time in the configured zone, so a daylight-saving change is visible before saving. A local time skipped by the change does not run.
- An enabled schedule with no run in the dispatcher's 100-day preview window, such as `0 0 30 2 *`, is a `schedules` error. Such a check would never run, and the Master could never mark it stale.

## Dispatcher calls

| Call | When | Failure |
|---|---|---|
| `next --schedule EXPR --timezone TZ --count 3 --after NOW` | Once per distinct schedule among enabled checks, after the shape checks pass. | Exit 2: a `schedules` error for each check that uses the expression, or one `timezone` error. |
| `validate --config SCRATCH/domains.json` | Only when every preview succeeded, because it would repeat the same refusals. | Exit 2: each line is keyed by its field (`domains[i].domain` → `domain`, timezone, checks and schedules → `schedules`, otherwise `review`). |

The dispatcher path is fixed: `domain-monitor/domain-dispatch.sh` next to `master/`. Arguments are passed as a list without a shell. Each call:

- runs in its own process group with standard input closed. On timeout, the whole group is killed (bash, jq, date), as in `domain_bridge._read_backend`.
- gets a minimal environment (`PATH`, `LC_ALL=C`) and a scratch directory as `TMPDIR`, `INFRAGUARD_CONFIG_DIR` and `INFRAGUARD_STATE_DIR`. The scratch directory is removed afterwards. The temporary configuration is created with mode 0600.
- has 5 seconds. The whole preview has 15 seconds. A timeout is a `review` error.

Output is accepted only in the documented form. For `next`, that is a JSON object that echoes the schedule and zone, with at most three runs, each `slot` a whole UTC minute in increasing order. For `validate`, exit 0 must print `Configuration is valid:`. Anything else is a `review` error: "unexpected output".

## Notifications

Notifications are not part of `infraguard.domain-config` v1, which rejects unknown fields. They are returned beside the configuration.

| Field | Default | Rule |
|---|---|---|
| `channel` | `none` | `none` or `telegram`. With `none`, other fields are dropped. |
| `connection` | `default` | Name of an existing bot connection: lowercase letters, digits, `-`, `_`, at most 32 characters. |
| `destination` | none | Required for Telegram. A chat ID, with the same pattern as `ALERT_TELEGRAM_CHAT_ID` in [alerting](alerting.md). |
| `notify_on_recovery` | `true` | `true` or `false`. |

Only the shape is checked. The preview does not look up the connection or contact Telegram, and a test notification remains a separate, explicit action. Bot tokens stay in `alerting.conf`: a `token` or any other unknown field is refused, and the value is never echoed.

## Interface

```python
import domain_setup
domain_setup.preview(draft_dict, now=None)        # now: epoch seconds, for tests
domain_setup.preview_body(raw_bytes, now=None)    # refuses > 16384 bytes before parsing
```

## Operator route

```
POST /api/v1/operator/domains/setup/preview
Content-Type: application/json

{"domain": "example.com", "timezone": "Europe/London", "checks": {...}, "notifications": {...}}
```

The route is on the Master-local [operator API](operator-api.md) socket, so only members of `infraguard-operator` can reach it. It reuses that API's request handling: the body is framed and bounded before it is read, and the caller's user ID must be verified (`SO_PEERCRED`).

| Request | Answer |
|---|---|
| Draft previewed, valid or not | `200` with `api_version` and the [result](#result) keys. Draft problems are in `errors`, keyed by step. Dispatcher timeouts and failures are `review` errors. |
| Body that is not JSON or not an object | `200`, `valid: false`, a `review` error. |
| `Content-Length` over 16384 bytes | `413 invalid_request`. The body is not read and the preview does not run. |
| Chunked body, repeated or malformed `Content-Length` | `400 invalid_request`, as for every operator request. |
| Media type other than `application/json` (optionally `; charset=utf-8`) | `415 unsupported_media_type`. |
| Query string | `400 invalid_request`. |
| Caller's user ID cannot be verified | `403 forbidden`. |
| `PUT`, `PATCH`, `DELETE` | `405 method_not_allowed`. |

A trailing slash is accepted. The connection is closed after each answer, as for incident actions. The route only previews: it writes nothing under the state directory or `/etc/infraguard`, runs no crontab, and sends no notification. The operator service already runs with a private `/tmp` (`PrivateTmp=true`), where the scratch directory is created and removed.

The operator API answers one request at a time, so a slow preview (at most 15 seconds) delays other operator requests until it finishes.

## Packaging

The Master package installs the preview and the dispatcher at the same relative paths as the repository, so `DISPATCH` resolves without configuration:

```
/usr/local/lib/infraguard-master/master/domain_setup.py
/usr/local/lib/infraguard-master/domain-monitor/domain-dispatch.sh   (0755)
/usr/local/lib/infraguard-master/domain-monitor/schedule.sh          (sourced)
/usr/local/lib/infraguard-master/domain-monitor/spool.sh             (sourced)
```

The probe, the submitter and the probe installer are not shipped: the preview runs only `next` and `validate`. The dispatcher needs `jq` and `flock`, which the Master installer already installs when missing, and `date`, `timeout` and `stat` from coreutils. Zone names are checked against `/usr/share/zoneinfo` (tzdata).

## Tests

```bash
python3 -m unittest tests.test_domain_setup -v
python3 -m unittest tests.test_operator_domains.SetupPreview -v
python3 -m unittest tests.test_domain_bridge.Packaging -v
```

The module tests use the real dispatcher with a fixed clock. Stand-in scripts cover timeout (including a grandchild process), malformed output, unexpected exits and refusal mapping. The route tests run a real operator server and check that the state directory is unchanged, that the scratch directory is removed, and that no `crontab`, `curl`, `systemctl` or `logger` runs. The packaging tests build the Master package in a scratch tree, unpack it, and run the preview from the unpacked layout.

## Known limits

- The `.com`-only rule and the 100-day horizon come from the dispatcher. A schedule whose next run is more than 100 days away, such as 29 February, is refused.
- A host without tzdata refuses every zone, including `UTC`, as an unknown zone. The Master installer does not install tzdata.
- A member name given twice in the draft is not refused; the last value is used.
