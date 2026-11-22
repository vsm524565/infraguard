# Roadmap

Updated November 20, 2026.

## Where InfraGuard stands

The 0.3.x releases are a **beta of the collection layer**. Agents on
Ubuntu, Debian and AlmaLinux (SELinux enforcing) collect nine
diagnostics, sign every message, and keep status changes while the
Master is down. The Master enrolls Agents, verifies signatures and
sequences, tracks online/stale/offline, and records every status change.
All 24 findings of the November 15 lab test are resolved.

It is not yet a monitoring service: nothing tells a person that
something is wrong, and the fleet's state can only be read as JSON files
on the Master. Version 1.0 closes that gap.

## Completed (0.3.x)

- Agent identity, Ed25519 signing, enrollment and registry.
- Heartbeats; fleet liveness (online, stale, offline) every 30 s in one
  pass (benchmarked at 500 Agents).
- Nine diagnostics: CPU, memory, disk, processes, services, network,
  connectivity, ports, clock.
- Status change log (7 days) and diagnostic history (24 h).
- Delayed results: status changes during a Master outage are kept and
  sent afterwards, protected by a signed sequence (Master 0.3.10,
  Agent 0.3.11).
- Time sync with chrony or the host's existing service; clock diagnostic.
- Reproducible, checksum-verified packages; transactional installers
  with rollback, SELinux labelling and a post-start stability check.
- Quiet, UTC-stamped logs; outages logged once at start and recovery.
- Recovery from process kill, reboot and Master outage verified on all
  three distributions.

## Version 1.0

The smallest release someone could rely on to know when a server needs
attention. Built in this order; each item has a design note in
`docs/architecture/` before code, as finding 10 did.

### 1. Alerting (Master)

The reason the product exists, and it decides what the operator view
must show.

- Rules on what the Master already records: a component's status
  change (WARNING, CRITICAL, back to OK) and an Agent going offline or
  back online.
- One alert per problem: a repeat of the same status is not a new alert;
  recovery sends a "resolved" notice.
- Delayed results are labelled ("disk CRITICAL 03:10–03:30, delayed,
  Master was down").
- Telegram first, email second (both before 1.0). A failed delivery is
  retried and logged, never silently lost.
- The Master's own outage: an optional outside heartbeat monitor, plus
  a report of any gap after recovery.
- A stopped monitored service makes the services status CRITICAL, and
  each service or application is its own incident.
- Design: `docs/architecture/alerting.md`.

Done when: on the lab, a disk filled past its threshold, a stopped
service, a failing application check, a stopped Agent and a stopped
Master each produce one alert and one resolved notice on Telegram, with
no duplicates.

### 2. Operator view (Master)

- A read-only command on the Master, for example
  `infraguard-master status`: every Agent with liveness, version, last
  seen and current problems; `status <agent>` for one Agent's components
  and recent changes.
- Open problems and their alert state, so the admin can see and close
  an incident (vision: the admin closes incidents).
- A web UI is after 1.0.

Done when: an admin answers "which servers have a problem now, and since
when?" without reading files as root.

### 3. Per-server thresholds (Agent)

- CPU, memory and disk thresholds settable in `agent.conf` (today they
  are fixed in the package; only `SERVICES` can be set per server), kept
  across upgrades like `SERVICES`, validated by the installer.

Done when: one Agent alerts at 95% disk while the others keep 90%.

### 3b. Application checks (Agent)

Server health does not show whether the application on it works.

- HTTP(S) and TCP checks per server in `agent.conf` (`APP_CHECKS`), run
  by the Agent each diagnostic cycle, reported as the `applications`
  component; each failing application is its own incident.
- At most 10 checks per server; response body and outside checks come
  after 1.0.

Done when: stopping a web application on one server gives one CRITICAL
and, after it starts, one RESOLVED naming that application.

### 4. Encrypted transport (Agent and Master)

- TLS between Agent and Master. Signatures already stop forged and
  replayed messages, but today everything, including the **enrollment
  token**, crosses the network in clear text; a captured token lets
  anyone enroll a rogue Agent while it is valid.
- The Agent pins the Master's certificate at install; no public CA
  needed. Plain HTTP stays available only as an explicit lab option.

Done when: a packet capture shows no readable message or token, and an
Agent refuses a Master with a different certificate.

### 5. Operations

- Uninstall for the Agent and the Master (keep or remove data, chosen
  explicitly).
- Master backup and restore of the registry, keys and history, documented
  and tested.
- Load test: about 100 simulated Agents at default intervals against the
  single-threaded receiver; record CPU, latency and rejected messages,
  and decide whether the receiver needs to change before 1.0.
- Master verified on AlmaLinux (SELinux enforcing) as well as Ubuntu.

### 6. Release

- Support matrix (distributions, versions, Master and Agent pairing).
- Release notes for 1.0 and an upgrade path from 0.3.x.
- Security review of the whole system.
- A full lab pass of every 1.0 feature on all three Agent distributions
  and both Master distributions before tagging `agent-v1.0.0` and
  `master-v1.0.0`.

## How each release is made

- Design note first for anything that changes the protocol, storage or
  what an admin sees.
- Every testable statement in a design (limits, file modes, log wording)
  has an automated test before the lab run.
- Lab runbooks are checked against the code before they are handed out;
  lab tests move to scripts that print PASS or FAIL with the evidence.
- Release gate: build, lab pass on every target distribution, then
  commit, PR and tag. A fix found before tagging is rebuilt under the
  same version; after tagging it is a new version.

## After 1.0

- Web UI, including a settings page for alert channels (after TLS and
  admin login; it reuses the setup module of Master 0.4.0, with tokens
  write-only).
- More delivery channels (chat, paging).
- External HTTP, DNS and TLS-certificate checks.
- Correlation of related alerts.
- Multiple Masters.
- Controlled remediation: explicit, allowlisted, authenticated and
  audited operations only (see `docs/06-security-model.md`). Remediation
  stays after observation, detection and alerting.
