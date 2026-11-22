# Roadmap

Updated November 22, 2026.

## Where InfraGuard stands

The 0.3.x releases are a **beta of the collection layer**. Agents on
Ubuntu, Debian and AlmaLinux (SELinux enforcing) collect nine
diagnostics, sign every message, and keep status changes while the
Master is down. The Master enrolls Agents, verifies signatures and
sequences, tracks online/stale/offline, and records every status change.
All 24 findings of the November 15 lab test are resolved.

Since Master 0.4.0 the Master alerts on Telegram, and since 0.4.2 it
also runs on AlmaLinux (firewall opened by the installer). It is still a
pilot: traffic between Agent and Master is not encrypted, and the fleet
can only be managed from the Master's command line. Version 1.0 closes
those gaps.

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
attention and to manage the fleet. Until it is reached, InfraGuard is a
**pilot**, not production-ready: Agent and Master talk plain HTTP.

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
