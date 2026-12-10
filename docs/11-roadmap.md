# Roadmap

The Version 1.0 sequence below was agreed on November 22, 2026. The
InfraGuard next-phase work is tracked separately below.

## Where InfraGuard stands

The 0.3.x releases are a **beta of the collection layer**. Agents on
Ubuntu, Debian and AlmaLinux (SELinux enforcing) collect nine
diagnostics, sign every message, and keep status changes while the
Master is down. The Master enrolls Agents, verifies signatures and
sequences, tracks online/stale/offline, and records every status change.
All 24 findings of the November 15 lab test are resolved.

Since Master 0.4.0 the Master alerts on Telegram, and since 0.4.2 it
also runs on AlmaLinux (firewall opened by the installer). The current
pilot has pinned Agent-to-Master TLS and a web panel with Add Server.
Signed release verification and Agent revocation remain production
prerequisites.

## InfraGuard next phase

| Order | Target | Status |
|---|---|---|
| 1. Next minor | Include the TLS receiver health check in the next package. | Fixed and verified on the live Master. The `9bd7abf` package passed the TLS-only health check after installation on the lab Master. Master 0.4.11 from `b9dd168` is published with verified HTTPS downloads. The installed live Master remains on 0.4.10. |
| 2. Next minor | Show failed systemd unit names separately from explicitly monitored services. Show gateway, DNS and HTTPS results separately, and make a gateway-only ping failure a warning when DNS and HTTPS pass. | All three lab Agents delivered signed diagnostics over pinned TLS. The installed Ubuntu package passed isolated checks for failed-unit reporting and gateway-only warning. Agent 0.3.15 from `b9dd168` is published with verified HTTPS downloads and is selected by the live Add Server catalog. Existing Agent upgrades and fresh production enrollment verification are pending. |
| 3. Next minor | Add panel Telegram setup, credential rotation, enable/disable, explicit test queueing and redacted delivery status. Use Domain Manager's workflow as a reference. | Implemented in local checkpoint `3273303`. The packaged Telegram flow passed 57 checks on the local Master VM using simulated delivery. The installed Notifications preview remains on its earlier build. |
| 4. aaPanel pilot | Reuse DSSA's read-only server analysis to identify aaPanel, active listeners, services and domains. Preview, select and bulk-add domains discovered on the server into InfraGuard. Repeated imports must preserve existing settings and history. | In progress. Import existing aaPanel inventory from the DSSA lab into InfraGuard. Lab VM .111 runs aaPanel-managed Nginx on port 80. The empty site list was verified before adding a static lab site with primary and alias hostnames. Both bindings returned HTTP 200 against .111. Verified in local checkpoint `27e42a5`: 24 packaged checks passed, including repeat import with existing settings, notification preferences and history preserved. Full discovery ran 1,069 tests with 20 skips and no failures. |
| 5. Next major | Use panel and listener ownership to distinguish the active web server from an unused distro unit. Extend discovery and server inventory import panel by panel against the DSSA lab. Keep manual Add Server and add a DSSA installer path with analyzer preflight, review and explicit execution. Both paths share enrollment and first-heartbeat verification and preserve Agent identity on ambiguous retries. | Local checkpoint `e54e6db` verified the InfraGuard analysis review and existing enrollment flow through the first accepted heartbeat. Listener ownership without process evidence is shown as inferred or unknown. Direct execution through DSSA remains pending. |
| 6. Final integration | Review what Domain Manager data can be imported into InfraGuard after the preceding implementation is complete. Confirm field mapping, duplicates and how schedules, notification preferences and history are handled before building the importer. Include domain removal here, retaining history by default. Keep purge and probe revocation separate. | The separate Domain Manager project is complete. InfraGuard integration is deferred until the earlier work is complete and the import scope is reviewed. |

Develop and verify on local servers first. Test the actual packaged builds,
including a TLS-only Master, aaPanel with its own Nginx, and DNS/HTTPS
success when the gateway ignores ping. Verify that repeating a server
inventory import preserves existing schedules, notifications and history.
Verify both installation paths on the local DSSA lab using simulated internet
access. Give Vivek the verified packages and evidence so he can carry out any
live server steps himself.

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
attention and to manage the fleet. Until the remaining production gates
are met, InfraGuard is a **pilot**.

Order decided November 22, 2026, "security first" (the reference build
in `infraguard-complete` is brought in one reviewed step at a time).
Each step has a design note in `docs/architecture/` before code, and
passes the release gate below.

| # | Step | Versions | Status |
|---|---|---|---|
| 0 | Alerting with Telegram | Agent 0.3.13, Master 0.4.0–0.4.1 | Done |
| 1 | AlmaLinux Master | Master 0.4.2 | Done |
| 2 | Operator view, as a Master API and a command line | | |
| 3 | Security: TLS, enrollment, remove-agent, signed releases | Agent and Master | |
| 4 | Thresholds and application checks | Agent | |
| 5 | Web UI stage a: view | Master | |
| 6 | Web UI stage b: manage | Master | |
| 7 | Operations | Agent and Master | |
| 8 | Web UI stage c: Agent updates | Agent and Master | |
| 9 | Release 1.0 | | |

Not in 1.0 unless needed sooner: email and Slack (Telegram is the only
channel), Ansible playbooks (after the owner's Ansible course).

### How software reaches servers

- **Today:** each server runs the bootstrap (`install-agent.sh`,
  `install-master.sh`) with the package URL and its SHA-256; installs
  and upgrades are the same transactional installer. Fine for the lab
  and a pilot, not for a fleet.
- **Step 3:** signed releases (Ed25519 release key kept off the Master
  and the package server) served over HTTPS; the bootstrap checks the
  signature, so no SHA-256 is pasted by hand.
- **Step 2:** the operator view shows each Agent's version, so outdated
  Agents are visible.
- **Step 7:** Master upgrades follow fixed rules: back up first; Master N
  accepts Agents N-1 and N-2, so the Master is upgraded first and Agents
  follow; alerts silenced during the upgrade.
- **Step 8:** Agents are updated from the web UI through the Master, by a
  small root updater that only installs a signed InfraGuard release
  newer than the current one, off on each server until enabled.
- **Later:** Ansible playbooks for Master installs and upgrades and first
  Agent installs; native `.deb`/`.rpm` packages if an organisation needs
  them.

### 0. Alerting (done)

One alert and one resolved notice per problem on Telegram: a component
CRITICAL at once or WARNING after 10 minutes, each monitored service on
its own, an Agent offline, the receiver not answering, results reported
late after a Master outage, gaps in alerting itself. Setup is offered by
the installer. Design: `docs/architecture/alerting.md`.

### 1. AlmaLinux Master

- The installer installs missing tools (`openssl`, `tar`), opens the
  Master's port when firewalld or ufw is running (recorded, so an
  uninstall can close it), rolls back cleanly after an early failure,
  and puts its commands in `/usr/sbin` (sudo on RHEL does not search
  `/usr/local/sbin`).

Done when: a fresh Master on AlmaLinux 10 (SELinux enforcing, firewalld
on) receives an Agent and sends its alerts, with no manual step.

### 2. Operator view (Master)

- A Master API with a command-line client: every Agent with liveness,
  version, last seen and current problems; one Agent's components and
  recent changes; incidents with acknowledge, close and silence (vision:
  the admin closes incidents). The web UI reuses the same API.
- Agent versions, so an admin sees which Agents are behind.

Done when: an admin answers "which servers have a problem now, and since
when?" and closes an incident without reading files as root.

### 3. Security (Agent and Master)

- TLS between Agent and Master. Signatures already stop forged and
  replayed messages, but today everything, including the **enrollment
  token**, crosses the network in clear text.
- The Agent pins the Master's certificate at install; no public CA
  needed. Plain HTTP stays only as an explicit lab option, and for
  moving existing Agents over.
- Single-use enrollment tokens; removing an Agent.
- Signed releases: an Ed25519 release key kept off the Master and the
  package server; installers check the signature instead of a SHA-256
  pasted by hand, over HTTPS.

Done when: a packet capture shows no readable message or token, an Agent
refuses a Master with a different certificate, and an unsigned package
is refused.

### 4. Thresholds and application checks (Agent)

- CPU, memory and disk thresholds per server in `agent.conf`, kept
  across upgrades, validated by the installer.
- HTTP(S) and TCP checks per server (`APP_CHECKS`), reported as the
  `applications` component; each failing application is its own
  incident. At most 10 checks per server.

Done when: one Agent alerts at 95% disk while the others keep 90%, and
stopping a web application gives one CRITICAL and one RESOLVED naming
it.

### 5–6. Web UI, stages a and b (Master)

Started only after step 3. A web process separate from the receiver,
with admin login and an audit log, built on the step 2 API. Technology
(Flask, a REST backend, PHP, ...) chosen when it starts.

- Stage a (view): fleet status, incidents, charts. Needs a longer
  history in a queryable store (for example SQLite).
- Stage b (manage): acknowledge, close, silence, enroll and remove
  Agents, alert settings (tokens write-only, using the 0.4.0 setup
  module).

### 7. Operations

- Uninstall for the Agent and the Master (keep or remove data, chosen
  explicitly; closes the firewall ports it opened).
- Master backup and restore of the registry, keys (including TLS) and
  history, documented and tested.
- Load test: about 100 simulated Agents against the single-threaded
  receiver; decide whether it needs to change.
- Master upgrades: back up first; Master N accepts Agents N-1 and N-2;
  alerts silenced during the upgrade.

### 8. Web UI stage c: Agent updates

- From the web UI, through the Master, a small root updater on each
  Agent installs a signed InfraGuard release newer than the current
  one, and nothing else. Off on each server until the admin enables it.
  The first item of the actions stage; needs steps 3 and 7.

### 9. Release

- Support matrix, release notes and an upgrade path from 0.3.x.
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

- Email and Slack channels, when needed (the reference build has an
  email channel ready to bring in).
- Ansible playbooks for Master installs and upgrades and first Agent
  installs.
- More delivery channels (paging).
- External HTTP, DNS and TLS-certificate checks.
- Correlation of related alerts.
- Multiple Masters.
- Controlled remediation: explicit, allowlisted, authenticated and
  audited operations only (see `docs/06-security-model.md`). Remediation
  stays after observation, detection and alerting.
