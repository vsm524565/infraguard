# Panel domain lifecycle (local verification)

`tests/test_panel_domain_lifecycle.py` checks the whole domain path on one machine, from an authenticated **Save** in the panel to the panel's domain read. It changes no production code. Every hop is the real program except the probe's network checks.

```
authenticated POST /api/v1/panel/domains/setup/save    (app.py -> domain_writes -> domain_setup_save)
  -> temporary domains.json, revision 1
domain-dispatch.sh run --config <that file> --now <slot>
  -> stand-in probe: tests/domain_documents.document(slot, checks, --config-revision)
  -> domain-submit.py (real Ed25519 key, registered with domain-probes.sh)
  -> receiver.py -> domain_bridge.ingest -> domain-backend.sh apply
operator_api.OperatorServer (temporary Unix socket, the receiver's state)
  -> PanelGateway -> authenticated GET /api/v1/operator/domains[/<domain>]
```

Run it:

```
python3 -m unittest tests.test_panel_domain_lifecycle -v
```

## Isolation

- All state is in temporary directories: the panel configuration and save journal, the Master state (probe registry, domain state, pending notifications), the probe key and config, the dispatcher's claims and spool, and the operator socket.
- The panel, the receiver and the operator API run in-process on `127.0.0.1` or a Unix socket. The stand-in probe makes no DNS, HTTPS or RDAP requests. Nothing is sent to Telegram. Pending notification files are written under the temporary Master state and are not read.
- The fixtures leave cron, packaging, installers and live paths untouched.

## Reused helpers

| Helper | From |
|---|---|
| `SaveCase` (session, `save`, `state`), `envelope` | `tests/test_panel_domain_save.py` |
| `PanelCase.call`, `session`, `Clock`, test credentials | `tests/test_panel_auth.py` |
| `Master` (receiver), `Probe` (key, registration, submitter), `DISPATCH`, `SUBMIT`, `current_slot` | `tests/test_domain_bridge.py` |
| `document`, `DOMAIN`, `epoch` | `tests/domain_documents.py` |

`Lifecycle.setUp` replaces `SaveCase.setUp`. The recording `Upstream` is replaced by a real `OperatorServer` on the receiver's state, so panel reads go through the real gateway and operator API.

## Clocks

- **Ingestion signatures use the real clock.** The receiver checks their freshness independently of the observation slots. The failure/recovery fixture captures one current minute and derives five preceding slots. Each dispatcher run receives its slot through `--now`.
- **Reads use a pinned clock.** The test replaces `operator_api.OperatorView` with a factory that passes `now=` for each read. Only the operator API's view of time changes. `time.time` is not patched, so the receiver's checks are unaffected. Staleness is checked by moving the read clock forward, not by waiting.

## What is verified

`SaveToFirstObservation.test_save_dispatch_ingest_and_read`

1. **Before anything:** the panel state lists no domains, and the operator list is empty.
2. **Configured but unobserved:** after Save, the file is at revision 1 with the domain, and the panel state lists it at revision 1. The operator list is still empty, and the detail answers `404 not_found`. (The panel UI combines these two reads into "Awaiting first observation".)
3. **Duplicate save:** the same request again answers `200 duplicate`, revision 1, and the file is unchanged byte for byte.
4. **Revision reaches the observation:** the dispatcher runs on the saved file and passes `--config-revision 1`. Every delivered document has `config_revision: 1`, and so does every check in the authenticated detail read. The spool is empty afterwards, with no `ERROR` in the dispatcher log.
5. **First observation:** the authenticated list shows the domain as `UP`, at the dispatched slot, `fresh`, with no open incidents.
6. **Duplicate ingestion:** the delivered HTTPS document is re-sent three ways: a raw signed POST (answers `200 duplicate`), the real submitter (exit 0), and a second dispatcher run for the same minute (which claims nothing). The detail read at the same pinned time is identical before and after, including `received_at`.

`FailureRecoveryStaleness.test_down_three_slots_opens_then_recovers_then_goes_stale`

7. **Failure:** one `UP` slot, then three slots where the apex answers HTTP 503 (the stand-in reads a control file). The list shows `DOWN` with `consecutive_failed: 3` and `last_success_slot` set to the `UP` slot. It has one open incident, an `availability` incident that is `active` and has `since_slot` set to the first failed slot.
8. **Recovery:** a passing slot gives `UP`, `consecutive_failed: 0` and `fresh`, with no open incidents. The same incident is now in `recent`, `recovered` at that slot.
9. **Staleness:** with the read clock at the last HTTPS slot + 300 s, the list is `fresh`. At + 301 s and + 3600 s it is `stale` (three expected one-minute slots plus the backend's 120 s grace). The detail's `https` check is `stale`, and the primary status keeps its last observed value (`UP`).

## Browser smoke check

An independent Chrome run over temporary loopback HTTPS saved the domain and showed **Awaiting first observation**. After the dispatcher delivered the fixture observation, reloading Domains showed a single **Up** row in its place. The Python tests below the browser layer remain the repeatable regression checks.

## Automated fixture limits

- **Real probe checks.** The probe is a stand-in. `tests/test_domain_probe.py` covers the probe itself against local fixtures, and `docs/architecture/domain-lab-test.md` covers the lab.
- **The hourly `http` and `mail_dns` checks.** They are disabled in the saved draft because `document()` has no rows for them, and at some wall-clock minutes they would fall into the dispatcher's 10-minute grace window. `dns`, `https`, `tls` (:00) and `registration` (09:00 UTC) keep their defaults. Whether `tls` or `registration` is due depends on the wall clock, so the test does not assert on either.
- **Saving a second domain or changing a revision** (revision 2 reaching observations). The save backend is create-only, and conflicts are covered in `tests/test_panel_domain_save.py`.
- **Notification delivery, expiry incidents, missed-slot gaps and probe authentication failures.** These are covered by `test_domain_alerting.py`, `test_domain_backend.py`, `test_domain_dispatch.py` and `test_domain_bridge.py`.
- **Browser automation.** The Python integration tests exercise authenticated HTTP reads. The browser smoke check is separate.
- **Cron, packaging, installed layout, TLS on the panel, and service accounts and permissions.**

## Timing notes

- Each test registers a probe (one `openssl genpkey`) and runs the dispatcher 2 to 5 times, with one submitter process per document. Expect seconds, not minutes.
- Deriving all five failure/recovery slots from one minute keeps them contiguous across a minute rollover. The real submitter signs each request at send time.
