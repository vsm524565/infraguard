# Progress Tracker

Legend: `[x]` complete, `[-]` in progress, `[ ]` planned.

## Foundation
- [x] Repository
- [x] Agent package
- [x] Master package
- [x] Installer
- [x] Package validation
- [x] Rollback
- [x] Automated package publishing

## Agent
- [x] Persistent identity
- [x] ED25519 keys
- [x] Heartbeat
- [x] Signed transport
- [x] UTC timestamps
- [x] Time synchronization
- [x] Agent runtime foundation

## Master
- [x] Enrollment
- [x] Registry
- [x] Public-key authentication
- [x] Heartbeat receiver
- [x] Fleet liveness
- [x] Status persistence
- [x] Status transition events
- [x] Event deduplication
- [x] Deterministic liveness tests
- [x] Agent/Master VM integration verification
- [x] Production receiver/service integration — operational on test VM.

## Diagnostics
- [x] CPU
- [x] Memory
- [x] Disk
- [x] Processes
- [x] Services
- [x] Network
- [x] Connectivity
- [x] Ports
- [x] Shared result model
- [x] Terminal formatter
- [x] JSON formatter
- [x] Persistent diagnostic logging
- [x] Multi-interface discovery
- [x] Multiple IPv4 address discovery
- [x] Multiple IPv6 address discovery
- [x] IPv4 default-route discovery
- [x] IPv6 default-route discovery
- [x] Private/virtual network discovery
- [x] Agent diagnostic reporting to Master — eight categories persisted.
- [ ] Master localhost diagnostic integration

## Runtime Reliability
- [x] Agent systemd service — installed, active and enabled.
- [x] Master systemd service — installed, active and receiving.
- [x] Automatic startup after reboot — verified on Ubuntu 26.04, Debian 13 and AlmaLinux 10.2.
- [x] Process failure recovery — SIGKILL recovery verified on Ubuntu 26.04, Debian 13 and AlmaLinux 10.2.
- [x] Reboot recovery verification — Agent reconnected to Master after reboot on Debian 13; services active after reboot on Ubuntu and AlmaLinux.
- [x] Agent continues running during a Master outage and resumes delivery — verified on Debian 13 and Ubuntu 26.04 (same PID through the outage, NRestarts=0).
- [x] Scheduled fleet liveness evaluation — `infraguard-fleet-liveness.timer` every 30 s (Master 0.3.2); registry lock shared with the receiver; online→stale→offline verified on .105.
- [x] Log rotation and retention — event log and install.log rotate at 1 MB, keep 5 (Master/Agent 0.3.4).
- [x] Bounded message/audit history — diagnostic history kept 24 h in hourly files; status changes kept 7 days (Master 0.3.4).
- [x] Controlled logging — Agent 0.3.2/0.3.3: quiet success path, outage logged once at start and recovery, UTC timestamps, clean stop, service states sent as metrics instead of printed. Master 0.3.3: only failed requests logged plus a 10-minute summary per Agent; liveness logs only status changes.

## Planned
Version 1.0 plan, decided November 22, 2026 ("security first"); scope,
order and completion criteria in `docs/11-roadmap.md`. Each step brings
in the reference build's tested work as reviewed PRs (option A).

- [x] 0. Alerting with Telegram: Agent 0.3.13, Master 0.4.0, 0.4.1
- [x] 1. AlmaLinux Master: Master 0.4.2
- [ ] 2. Operator view, as a Master API and a command line (incidents, acknowledge, close, silence, Agent versions)
- [ ] 3. Security: TLS with a pinned certificate, single-use enrollment tokens, remove-agent, signed releases over HTTPS
- [ ] 4. Per-server thresholds and application checks (HTTP, TCP)
- [ ] 5. Web UI stage a: view (fleet status, incidents, charts; admin login, audit log)
- [ ] 6. Web UI stage b: manage (acknowledge, close, silence, enroll, remove, alert settings)
- [ ] 7. Operations: uninstall, backup and restore, load test, Master upgrade rules
- [ ] 8. Web UI stage c: Agent updates through a signed-release updater, off per server until enabled
- [ ] 9. Release 1.0: support matrix, release notes, security review, full lab pass

Not in 1.0 unless needed sooner: email and Slack (Telegram is the only
channel; the reference build's email channel is ready to bring in),
Ansible playbooks (after the owner's Ansible course).

Releases so far in this plan:
- [x] Master 0.4.8 (roadmap step 2, close; silence still open): released and tagged (`master-v0.4.8`, PR #38). The operator API and CLI close an active or recovered incident with a reason (1–160 printable characters, kept in the record and the audit), under the alert-engine lock with a revision check; a retry with the same reason changes nothing and another reason is refused. A closed occurrence keeps its ID while active, gets no reminders, never reopens, and a newer problem after its recovery opens a new incident. The alert engine now saves each run as one unit through a durable commit record (`alerts/commit.json`), completed by the next run if interrupted, and operator writes wait (503) while one is pending; the receiver keeps change files in arrival order after a clock step back. Silence remains open.
  - **Verified November 28, 2026** on Ubuntu 24.04.4 (.105, ext4) and AlmaLinux 10.2 (.118, XFS, SELinux Enforcing), archive SHA-256 `ae9127b9b96381d1cc5fad0cb7c1e6b09a30dbb2f44fc0c1282ae371a65c43c8`. All 23 installed-file pins matched. The operator regression and the close lab passed on both, including the installed sandbox's sync of its read-only `alerts/` directory, close outcomes (stale revision, same-reason retry, another reason, acknowledge after close, recovered close), actor and audit, the pending-save fence and its completion, and restart persistence. .118 showed zero AVC denials. Agent liveness stayed at baseline and no Telegram messages arrived. The first .118 run expected ext4 and stopped before any request; the XFS rerun passed.
  - **Verified offline:** power loss at every step of a save and of its completion, durable retirement of the commit record, change-file order after a clock step back, and malformed commit records (full offline suite, 439 tests). Open: the domain pending-directory sync (GAPS). Controlled signed ingestion and the .118 active-Agent check remain in the final end-to-end plan.
- [x] Master 0.4.7 (roadmap step 2, acknowledgement; close and silence still open): released and tagged (`master-v0.4.7`, PR #36). The operator API and CLI acknowledge active incidents with a revision check under the alert-engine lock, persist the actor and time, and record an audit event. Close and silence remain open.
  - **Verified November 28, 2026** on Ubuntu 24.04.4 (.105) and AlmaLinux 10.2 (.118, SELinux Enforcing), archive SHA-256 `d5a6b4b8087186e5b023c92617202c85cf6133368f29adadce9390614d6fc576`. All 23 installed-file pins matched. The operator regression and acknowledgement lab passed on both, including narrow writable paths, bounded lock contention, stale revision and duplicate behavior, audit and restart persistence. .118 showed zero AVC denials. Agent liveness stayed at baseline and no Telegram messages arrived. Lab sheet row 98.
  - **Verified offline:** acknowledgement reset on reopen, custom-state reinstall behavior, and audit failure paths. Controlled signed ingestion and the .118 active-Agent check remain in the final end-to-end plan.
- [x] Master 0.4.3 (domain monitoring pilot for vivekshyamm.com, a workstream outside the 1.0 plan; PRs #24, #26, #27): accepts Ed25519-signed results from a domain probe on `POST /api/v1/domain-results` (plain HTTP accepted for the pilot, moves to TLS in step 3); a Bash backend keeps current state, 7-day history, freshness and availability incidents (3 failed slots open, a newer success recovers); DOWN/UP alerts go through the existing Telegram outbox; `domain-probes.sh add|list|remove`; `jq` is now a prerequisite (installed when missing). Fixes: an AlmaLinux upgrade with `TIME_SYNC_MODE=existing` rolled back (restorecon on removed time-sync files, present since 0.4.2); the timestamp is checked before the signature. Probe side, not part of the Master package: `domain-monitor/install-probe.sh` (cron every minute, bounded spool). Verified November 26 on AlmaLinux 10.2 (.118, SELinux enforcing) with the full plan in `docs/architecture/domain-lab-test.md` and on Ubuntu 24.04 (.105): upgrade from 0.4.2 by the bootstrap, Agents still reporting, incident and recovery with one Telegram message each on both. The lab found incidents never opening on jq 1.7.1 (Ubuntu 24.04, AlmaLinux 10 ship it; the tests had run on 1.8) and a probe orphan holding the dispatch lock; both fixed before release. Open: 24-hour size measurement.
- [x] Master 0.4.6 (roadmap step 2, read-only baseline complete; incident actions still open): domain list and detail (`infraguard-operator domains`, `domain DOMAIN`) through the installed, sandboxed operator service.
  - **Read consistency:** a reproduced read/write race is fixed: about 0.5% of reads during an apply gave a spurious 503 before, none after. Reads hold the domain lock shared and open it read-only; apply takes the lock before publishing; published state without its lock gives 503.
  - **Isolation:** each read runs in its own process group with a private scratch directory, both stopped or removed on a timeout. A scratch directory that cannot be created gives 503. Fleet and incident reads are unaffected by a domain failure.
  - **Verified November 27** on Ubuntu 24.04 (.105) and AlmaLinux 10.2 (.118, SELinux enforcing), archive SHA-256 `bd117c91e551cec31ac1b26c401858642a15289b54d4b3c8c82b499642628edf`. All 21 installed files matched the reviewed archive, and both lab scripts passed on both Masters: the 0.4.5 operator regression and the 0.4.6 domain-reads check.
    - The domain-reads check ran a copy of the installed unit (same identity and sandbox) on throwaway state with synthetic domains: expiry, incidents, paging, error codes, a writer holding the lock, private scratch, reads changing nothing, unreadable state.
    - .118: Enforcing, 0 AVC denials. Agent liveness unchanged. No Telegram messages.
  - **Open:**
    - controlled signed ingestion, in the final end-to-end test with the .118 active-Agent check;
    - recovery from an interrupted apply (not claimed);
    - the jq version banner on .118 printed without a number (reads worked): record `rpm -q jq` at the next lab check.
- [x] Master 0.4.5 (roadmap step 2, read-only operator service; incident actions still open): packages the read-only operator API as `infraguard-operator.service` and adds the `/usr/bin/infraguard-operator` command.
  - **Service:** it runs as `infraguard-master` with primary group `infraguard-operator`, and the group is created only when missing. The socket is `/run/infraguard-operator/operator.sock`, mode 0660, in a 0750 runtime directory. The sandbox is ProtectSystem=strict, ProtectHome, PrivateTmp, PrivateDevices, NoNewPrivileges and AF_UNIX only.
  - **Installer:** it enables the service, checks the socket and makes one root read; the unit and command are part of backup, rollback and SELinux relabel.
  - **API hardening found in the lab:**
    - The request body is drained before answering, so a write method reliably gets 405.
    - Body framing is checked before routing: Transfer-Encoding or a duplicate Content-Length gives 400, over 64 KiB gives 413.
    - The whole body must arrive within 10 s in total.
    - A client hang-up is logged as one line instead of a traceback.
  - **Verified November 27** on Ubuntu 24.04 (.105) and AlmaLinux 10.2 (.118, SELinux enforcing) with the 0.4.5 operator lab script (revision 5), on archive SHA-256 `c0f6dbf95a7a758a967eb1592ce1dc04c98f6da027b45194e3f3ff19c0fa3d23`: ALL PASS on both. Checks covered member access and outsider refusal; a member cannot read secrets or state; 405 for writes; the sandbox; the service recovered and answered after a restart and after SIGKILL; the receiver unaffected when the API is stopped; journal clean; 0 AVC denials; Agents unchanged (.105 three online).
  - **Telegram:** one alert pair during the round, CPU CRITICAL at 92.9% for Agent `infraguard-agent-alma` on .105 (07:49 UTC, resolved 07:50). This is consistent with normal Agent metric alerting and is unrelated to the Master-only test; the cause of the CPU spike is not established.
  - **Held for the final test:** .118 has no active Agent, so its Agent-side behaviour is left for the final end-to-end test.
- [x] Master 0.4.4 (roadmap step 2, prerequisite for the operator service): the receiver publishes a new Agent's registry record atomically: a 0600 temporary file in the registry directory, flushed to disk, then a hard link that never replaces an existing record. A read never sees a partial record, and a cleanup failure after publication still counts as enrolled (200, token consumed). Also in main since PR #30, not yet packaged: the read-only operator API and `infraguard-operator` CLI (`docs/architecture/operator-api.md`). Verified November 26 on Ubuntu 24.04 (.105) and AlmaLinux 10.2 (.118, SELinux enforcing) with `work/lab-0.4.4-enrollment-check.sh`: 200 and token consumed, record 0600 `infraguard-master`, no temporary files, duplicate refused with the record unchanged, `var_lib_t` label verified, no AVC denials, Agents still online.
- [x] Master 0.4.2 (AlmaLinux Master, step 1 of the 1.0 plan): installs missing openssl/tar (installer and bootstrap); opens MASTER_PORT in firewalld or an active ufw (runtime and saved rules added separately, no reload; recorded in firewall-ports; closed again if the step fails; INFRAGUARD_FIREWALL=no skips it); a fresh install that fails before the unit step no longer reports its rollback as incomplete; commands in /usr/sbin. Adapted from the reference build (D-M5-2, D-M5-5, D-M6-1, D-M6-2). Verified November 22 on a fresh AlmaLinux 10.2 Master (.118, SELinux enforcing, firewalld on): port opened and recorded, no AVC denials, an Agent connected with no manual firewall step, Telegram alerts sent through `sudo infraguard-alerts setup`.
- [x] Master 0.4.1: offline alerts give the time of the last heartbeat and the full offline duration (0.4.0 counted from the offline decision, about 5 minutes late); while a server is offline its component alerts wait and are sent when it is back if still open (design: "server offline rather than every component"). Both found by comparing with the reference build. Verified November 22: the OFFLINE alert for an Agent moved off .105 gave its last heartbeat time.
- [x] Agent 0.3.13 (alerting D3): a monitored service STOPPED or FAILED makes services CRITICAL; NOT_INSTALLED, starting, stopping or unreadable makes it WARNING; with `TIME_SYNC_MODE=existing` the default list leaves out the time service. Verified November 20 on all three Agents: stopping cron gave CRITICAL and starting it gave OK; Debian in existing mode reports only cron and sshd. Finding 25 (installer cannot return a server to the default service list): upgrade check documented, installer option later.
- [x] Master 0.4.0 (alerting with Telegram): change records per monitored service and for a first result that is not OK; `GET /api/v1/health`; `infraguard-alerts` timer every 30 s (incidents, hold times, flapping, reminders, silences, bursts as one summary, results reported late, gap report, receiver check, outside heartbeat, outbox with retries); Telegram setup offered by the installer and `infraguard-alerts setup|test|status`. 33 shell suites and 109 Python tests pass. Verified November 21–22 on Master .105 with all three Agents: one alert and one resolved notice each for a stopped service, a disk past 90%, an Agent offline, the receiver down; gap reports; a problem reported late after a 7-minute Master outage; token never logged. The lab found a CRITICAL dropped when it began and ended during a short Master outage (results under 5 minutes old, so not marked delayed); fixed before release: a problem that lasted its hold time is sent once with both times.
- [x] Delayed results (finding 10): Master 0.3.10, Agent 0.3.11 and 0.3.12; see Lab Validation below.

## Current Milestone

Step 2 of the 1.0 plan: the operator view. Acknowledgement (Master 0.4.7) and close (Master 0.4.8) are released. Silence is pending.

Status: pilot, not production-ready (plain HTTP between Agent and
Master). Released and tagged: Agent 0.3.13 (`agent-v0.3.13`), Master
0.4.8 (`master-v0.4.8`). Findings 1–24 of the November 15 lab test are
resolved or closed (14 without a code change, 17 lab-only); finding 25
(installer cannot return a server to the default service list) is open
with a documented workaround.

Lab: Masters .105 (Ubuntu 24.04, main) and .118 (AlmaLinux 10.2,
`infraguard-master-alma`, second Master for tests); Agents .103 (Ubuntu
26.04), .20 (Debian 13), .104 (AlmaLinux 10.2). Every lab VM has the
offline snapshot `pre-infraguard-complete`. Telegram: bot
`@infragaurd_bot`, group "nfraGuard Lab".

Open items outside the plan:
- Replace the Telegram bot token (`/revoke` in @BotFather, then
  `sudo infraguard-alerts setup` on .105 and .118): it was once sent over
  plain HTTP to a lab stand-in by the reference build session.
- Finding 25: an `INFRAGUARD_SERVICES=default` installer option.

Earlier milestones: Runtime Reliability (complete November 16, 2026),
then Agent CPU cost (0.3.6), receiver hardening (Master 0.3.5), service
names (Agent 0.3.7), Agent version in the registry (Master 0.3.6),
time-sync dependency (Agent 0.3.8 / Master 0.3.7), fleet liveness in one
pass and Master time-sync opt-out (Master 0.3.9).

### Agent OS support verification

| Family | Version used in the lab | Evidence |
|---|---|---|
| Ubuntu | 26.04 | Existing Agent verified with pinned TLS. A fresh Ubuntu 26.04.1 VM completed interactive enrollment and sent its first heartbeat in the December 8 pilot. |
| Debian | 13 | Existing Agent verified with pinned TLS. Fresh interactive enrollment still needs a pilot run. |
| AlmaLinux | 10.2 | Existing Agent verified with pinned TLS and SELinux enforcing. Fresh interactive enrollment still needs a pilot run. |

The Add Server options identify families. The table records versions tested and
does not establish compatibility for other versions in those families.

### Lab Validation — November 15, 2026

Environment: Master 192.168.56.105 (Ubuntu 24.04), Agents 192.168.56.103 (Ubuntu 26.04), 192.168.56.20 (Debian 13), 192.168.56.104 (AlmaLinux 10.2, SELinux enforcing).

- [x] Master v0.3.0 upgrade with SHA-256 verified bootstrap; existing Agent reconnected.
- [x] Debian 13 Agent install, enrollment and eight-category diagnostic persistence.
- [x] AlmaLinux 10.2 Agent install, enrollment and diagnostics — 0.3.0 needed a manual SELinux relabel; 0.3.1 installs with SELinux enforcing and no manual steps.
- [x] Offline detection and recovery via manual `fleet_liveness.sh` run.
- [x] Agent survives Master outage (curl exit 7, runtime continues).
- [x] SIGKILL process recovery and reboot recovery on Ubuntu 26.04, Debian 13 and AlmaLinux 10.2.
- [x] AlmaLinux SELinux relabel survives reboot (`runtime.sh` stays `bin_t`, Agent runs as `unconfined_service_t`); it is still lost on reinstall.

Resolved in Agent 0.3.1 (verified on all three Agents the same day):
- [x] SELinux labels: plain copy instead of `cp -a`, a `semanage fcontext` rule labels `agent/runtime.sh` as `bin_t`, then `restorecon`. AlmaLinux installs with no manual steps; the Agent runs as `unconfined_service_t` and `NoNewPrivileges` stays on.
- [x] Install success check: the installer watches the service for 15 s (state, main PID, `NRestarts`) and rolls back if it does not stay running.
- [x] Agent package checksum: bootstrap and installer both require `AGENT_PACKAGE_SHA256`; a wrong checksum is refused before extraction.

Resolved in Master 0.3.1:
- [x] Master installer uses the same plain copy, `restorecon` on SELinux hosts, and 15 s stability check. Upgrade verified on .105 (Ubuntu); all three Agents reconnected. The SELinux path is unit-tested but not yet run on an SELinux Master.

Resolved in Master 0.3.2:
- [x] Fleet liveness runs automatically every 30 s; the receiver and the timer share a registry lock so neither overwrites the other.
- [x] Enrollment token is no longer printed; receiver output is unbuffered so the journal shows it.

Resolved in Agent 0.3.2:
- [x] Same failure no longer logged as both ERROR and WARN; an outage logs one WARN and one recovery line.
- [x] Runtime log lines use UTC with a `Z` suffix.
- [x] A normal stop exits 0 (was 143).

Resolved in Agent 0.3.3 / Master 0.3.3:
- [x] Monitored service states reach the Master (they were only printed before).
- [x] Master access log shows failed requests only, with a 10-minute summary of accepted ones.
- [x] Fleet liveness logs only status changes.

Resolved in Master 0.3.4:
- [x] Diagnostic history bounded to 24 h (one append per message instead of rewriting the whole file); 7-day status-change log; event log and install.log bounded.

Resolved in Agent 0.3.5:
- [x] CPU usage measured from two `/proc/stat` samples instead of parsing `top`; an idle CPU no longer reads 100% (finding 23). Load test still detected as CRITICAL.

Resolved in Agent 0.3.6 (November 17, 2026):
- [x] Agent CPU cost (finding 16): JSON escaped in Bash instead of one `python3` per value (172 starts per cycle -> 0), metrics serialised once per message. 0.26% of one core at default intervals (was 2.1%), 0.63% at test intervals (was 6.7%).

Resolved in Master 0.3.5 (November 17, 2026) — receiver hardening:
- [x] Request bodies over 64 KB refused with 413 before reading; 15 s request timeout so a stalled client cannot block other Agents.
- [x] Replay protection: signed message timestamps must be within 5 minutes of the Master clock; each heartbeat must be newer than the last accepted one (409 otherwise).
- [x] Enrollment token compared in constant time (`hmac.compare_digest`).
- [x] `last_seen` uses the Master clock; new enrollments store ISO times (finding 11).

Resolved in Agent 0.3.7 (November 17, 2026):
- [x] Monitored service names per distribution (finding 6): default `sshd|ssh cron|crond chronyd|chrony`, reported under the first name everywhere; a per-server `SERVICES` in `agent.conf` (or `INFRAGUARD_SERVICES` at install) wins and survives upgrades.

Resolved in Master 0.3.6 (November 17, 2026):
- [x] Registry details follow the Agent (finding 24): each accepted heartbeat updates `agent_version` and `hostname` (plausible values only) and records an `agent_details_changed` event; verified 0.3.0 -> 0.3.7 on all three Agents.

Resolved in Agent 0.3.8 / Master 0.3.7 (November 18, 2026):
- [x] Agent and Master start without a reachable time server (finding 9): time sync is `Wants=` instead of `Requires=` (still ordered first, bounded to 150 s); the Agent logs one warning instead of exiting. New `clock` diagnostic: synchronised state, offset and time source; WARNING when not synchronised, CRITICAL at 60 s offset. `INFRAGUARD_TIME_SERVERS` adds internal time servers to chrony. Verified on Debian .20 with NTP blocked.

Resolved in the build scripts (November 18, 2026):
- [x] Reproducible packages (finding 15): fixed file times (`SOURCE_DATE_EPOCH`, default 2026-01-01), root owner, sorted entries, gzip without a time stamp, so a rebuild gives the same SHA-256. A published version is never overwritten with different bytes (`ALLOW_REPUBLISH=1` only for unreleased versions). First applies to the next release.

Resolved in Master 0.3.8 (November 18, 2026):
- [x] `master.conf` no longer carries a stale `MASTER_VERSION` (finding 21): not written on new installs, removed in place on upgrade; the installed `VERSION` file is the only version record. First reproducible package (same SHA-256 across builds).

Resolved in Agent 0.3.9 (November 18, 2026):
- [x] Schedule drift (finding 13): heartbeats and diagnostics each have a due time on the monotonic clock (`/proc/uptime`), so work time no longer adds to the interval and a wall-clock step cannot move the schedule; missed slots are skipped with one warning; invalid intervals refused at start-up. Verified: 13 cycles per Agent within -0.5..+1.24 s of schedule.

Resolved in Agent 0.3.10 (November 18, 2026):
- [x] Time-sync opt-out (finding 5): the installer says that chrony replaces systemd-timesyncd and how to opt out; `INFRAGUARD_TIME_SYNC=existing` keeps the host's own time service (the clock must already be synchronised) and removes InfraGuard's time-sync unit; the mode is saved as `TIME_SYNC_MODE` for upgrades; the clock diagnostic falls back to `timedatectl` in that mode. Verified on Debian .20 with systemd-timesyncd. Clean-up batch (findings 5, 13, 15, 21) complete.

Resolved in Master 0.3.9 (November 18, 2026):
- [x] Fleet liveness in one pass: `fleet_liveness.py` evaluates the whole registry in one Python process, using the receiver's registry lock (taken per Agent), event log and rotation; the duplicate Bash `events.sh` and `liveness.sh` are removed. 500 simulated Agents: 0.10 s steady state instead of 14.7 s. Verified on .105: online→stale→offline→online for AlmaLinux .104, timer run 111 ms CPU.
- [x] Master time-sync opt-out: `INFRAGUARD_TIME_SYNC=existing` for the Master installer, saved as `TIME_SYNC_MODE` in `master.conf`; the default chrony mode now says it replaces systemd-timesyncd.

Open findings from this validation (full list in the lab test sheet):
- Results sent while the Master is down are lost (finding 10). Decided November 18, 2026: keep results that change a component's status and send them after recovery, protected by a signed sequence number; heartbeats are not resent. Design: `docs/architecture/delayed-results.md`. Master side done in Master 0.3.10 (protocol 2 diagnostics with a sequence accepted up to 24 h late and stored as delayed; protocol 1 unchanged; verified on .105 with the current Agents). Agent side done in Agent 0.3.11 (`agent/pending.sh`): verified November 20 on Ubuntu .103 with the Master down for 8 minutes; a services change to CRITICAL and back was kept, delivered after recovery, and recorded by the Master as two delayed changes with their real times. The lab found kept files created 0644 (inside a 0700 directory); the Agent service now sets `UMask=0077`, rechecked on .103 after reinstalling the rebuilt 0.3.11 (kept files and `last-status` 0600). Note: a cleanly stopped monitored service changes only a metric, not the services status, so it is not kept; whether it should change the status belongs to the alerting stage. Agent 0.3.12 fixes the "Delivered N delayed result(s)" log line, which printed the server's local time labelled UTC on servers set to IST (Debian, AlmaLinux); the times are now formatted with `date -u`. A first attempt (`local TZ=UTC` around bash's `printf %()T`) passed the tests but not the lab, because a TZ that is not exported does not reach the C library; the test now runs with IST in `/etc/localtime` and TZ unset, as on the servers. Verified November 20 on all three Agents (Ubuntu in UTC, Debian and AlmaLinux in IST): kept results delivered after a Master outage, Delivered times in UTC matching the Kept lines.

## Completed Milestones

### Master Installer Transaction and Recovery — November 12, 2026

- [x] Master software backup and rollback.
- [x] External runtime backup and restoration.
- [x] Recovery manifest and SHA-256 verification.
- [x] Original systemd service-state restoration.
- [x] Fresh-install and upgrade failure handling.
- [x] Unsafe archive validation.
- [x] Bootstrap checksum verification before extraction.
- [x] Installer checksum verification before activation.
- [x] 72/72 local regression assertions passed.
- [x] Controlled same-version upgrade on Master VM.
- [x] Master service active and enabled after upgrade.
- [x] Agent-to-Master HTTP 200 communication verified.
- [x] Eight diagnostic categories retained.
- [x] Diagnostic history continued updating.
- [x] Existing recovery artifacts and backup preserved.

Validation environment:
- Master VM: 192.168.56.105
- Agent VM: 192.168.56.103
- InfraGuard version: 0.3.0

Remaining:
- Real failure-injection rollback on disposable VMs.
- Reboot recovery validation.
- Process-failure recovery validation.
- Log and diagnostic retention.

### Agent Installer Recovery and Runtime Integration — November 2026

- Agent software backup and rollback.
- External runtime configuration backup and restoration.
- Recovery manifest and SHA-256 integrity checks.
- Original systemd service-state restoration.
- Fresh-install failure handling.
- Package structure and unsafe archive validation.
- 51 regression/unit test cases passed.
- 5 installer integration scenarios passed.
- Controlled same-version upgrade completed on Agent VM.
- Existing Agent identity and configuration retained.
- Master received HTTP 200 messages after upgrade.
- Eight diagnostic categories persisted successfully.
- Post-upgrade Agent service health verified.

Remaining:
- Real rollback failure-injection on disposable VMs.
- Reboot and process-failure recovery testing.
- Master-side installer deployment validation.

### Reliable authenticated Agent heartbeat state
- Agent identity
- Agent key pair
- Authenticated heartbeat
- Master registry
- Online state
- Stale detection
- Offline detection
- Offline→online recovery
- Status transition events
- Event deduplication
- Deterministic liveness tests
- Agent/Master VM integration verification

### Shared Node Diagnostic Pipeline
- CPU, memory, disk and process diagnostics
- Service and network diagnostics
- Connectivity and listening-port diagnostics
- Shared result model
- Terminal, JSON and logging consumers
- Multi-interface IPv4/IPv6 discovery
- Private/virtual network visibility
- Complete local diagnostic verification

## Rule
Update this tracker whenever a meaningful milestone changes before the corresponding Git checkpoint.
