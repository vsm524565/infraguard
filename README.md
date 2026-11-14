# InfraGuard — reproducible development and lab runbook

**Project:** InfraGuard | **Development version:** 0.3.0 | **Status (2026-11-14):** Runtime Reliability, lab validation

InfraGuard is a Linux observability/SRE project. A lightweight **Bash Agent** observes a Linux node, generates signed heartbeat and diagnostic messages, and sends them to a **Python Master** which authenticates, stores and evaluates them. The goal is reliable detection and reporting before any automatic remediation is introduced.

> **Read before installing:** This documentation-only branch is based on an **older remote source tip from September 2026**, not the newer November laptop checkout. It preserves verified November development evidence, but does not include the seven unpushed local commits or uncommitted resilience patch. **Do not deploy installers from this documentation branch**. First synchronize and review the current laptop source, run regression suites and verify SHA-256-pinned bootstrap arguments. Exact November installation commands are unavailable in the accessible source, so they are deliberately not invented.

## Architecture and trust

~~~mermaid
flowchart LR
    subgraph AGENT["Monitored Linux node — Bash Agent"]
      U["systemd: infraguard-agent.service"] --> H["Signed heartbeat"]
      U --> C["Eight diagnostic collectors"]
      C --> R["Result model and JSON"]
      R --> S["Ed25519 signing"]
      H --> X["HTTP transport"]
      S --> X
    end
    X -->|"POST /api/v1/messages"| M["Python Master receiver :8080"]
    M --> V["Registered public-key verification"]
    V --> D["Registry, status/events, diagnostics"]
    D --> L["Liveness evaluation"]
    L -.-> F["Planned: correlation, alerts, remediation"]
~~~

The Agent owns its **private Ed25519 key**; Master has its registered public key. JSON messages are canonicalized before signing. The verified lab used **HTTP** on a private VirtualBox network; signature authentication is **not transport encryption**. Production TLS, durable queueing, self-healing and alerting are not verified.

## Feature status — distinguish verified from intended

| Capability | Status | Evidence |
|---|---|---|
| Eight collectors: CPU, memory, disk, processes, services, network, connectivity, ports | **IMPLEMENTED & VERIFIED (lab)** | Source and eight persisted diagnostic categories |
| Thresholds and OK/WARNING/CRITICAL diagnostic results | **IMPLEMENTED & VERIFIED (lab)** | Collector source and diagnostic output |
| Persistent Agent ID, time synchronization, Ed25519 signing | **IMPLEMENTED & VERIFIED (lab)** | Source, accepted heartbeat, real-signature tests |
| Python Master receiver, Agent registry, liveness, transition events and diagnostic history | **IMPLEMENTED & VERIFIED (lab)** | Authenticated messages and persisted results |
| systemd units and reboot recovery for Agent and Master | **IMPLEMENTED & VERIFIED (lab)** | 2026-11-12 VM reboot tests |
| Master installer transactional backup/rollback and checksum-pinned releases | **IMPLEMENTED & VERIFIED (lab)** | 72/72 Master assertions; successful same-version upgrade |
| Agent timeout and nonfatal delivery patch | **IMPLEMENTED — NOT FULLY VERIFIED** | Eight *uncommitted* source files; local tests 10/10 and 8/8, no live post-patch acceptance |
| Durable offline queue and replay | **PLANNED** | No verified durable buffer; fresh messages may be attempted after recovery |
| Bounded retention, production TLS, web UI, alerts, RCA, error budgets, restart caps, dynamic checks and controlled remediation | **PLANNED** | Not verified working features |

## Repository layout

~~~text
agent/                    runtime.sh, heartbeat.sh, send_heartbeat.sh, diagnostic.sh,
                          send_diagnostic.sh, signing.sh, identity.sh, enrollment.sh
core/                     results.sh, diagnostics.sh
modules/                  cpu.sh, memory.sh, disk.sh, processes.sh, services.sh,
                          network.sh, connectivity.sh, ports.sh
protocol/                 messages.sh, json.sh
transport/                http.sh
master/                   Python receiver, verification, registry, liveness and events
config/infraguard.conf    Monitoring settings
installer/                Agent installer and time-sync support
master-installer/         Master installer and time-sync support
packaging/                Builders, bootstrap installers and systemd source units
tests/                    Installer, transaction, recovery, endpoint and resilience suites
docs/                     Architecture, installation, testing, troubleshooting, project state
~~~

**Version caveat:** Some of these paths exist only in the later November laptop checkout. In particular the September remote package builder lacked some diagnostic dependencies. Verify the actual source tree before following the instructions.

## Prerequisites and supported environments

**Observed workstation:** Ubuntu Linux, Bash, Git, Python 3 virtual environment, OpenSSL with Ed25519 support, curl, tar, sha256sum, VirtualBox. **Observed test deployment:** Ubuntu Linux Agent and Master VMs using systemd, dedicated service accounts, an isolated host-only/private network, and port **8080** on Master. Agent distributor used **8000** and Master distributor **8001** on the development workstation; these are lab distribution ports, not mandatory production architecture.

Tools needed by Linux collectors include iproute2, ping, getent, systemctl, awk and common coreutils. Exact pinned dependency versions and a fully supported distro matrix were **not recovered**. Agent/Master acceptance was performed on Ubuntu; Debian 13 and AlmaLinux 10 VMs were started in the broader lab but their current functional acceptance is not established.

## Step-by-step reproduction — execution order

### 1. Verify repository and preserve laptop changes

**Run on developer workstation as normal user (no sudo):**

~~~bash
cd ~/projects/infraguard
git branch --show-current
git status --short
git rev-parse HEAD
git remote -v
git fetch origin
git log --oneline --left-right origin/feature/installer-hardening...HEAD
~~~

The latest user-confirmed local commit is **8ee0d4a8a1a593c64a6bbd0d43cb0fbc7ab4a847**, seven commits ahead of the September remote feature branch, with **eight modified Bash sources and two new resilience tests**. **Never reset or clean the working tree** while following this runbook. Set local commit identity only in the actual local checkout:

~~~bash
# Developer workstation, normal user
git config --local user.name vsm524565
git config --local user.email vsm524565@gmail.com
~~~

### 2. Inspect dependencies and current installer contract

**Developer workstation, normal user; no installation occurs:**

~~~bash
command -v bash git curl openssl python3 tar sha256sum
openssl version
python3 --version
cd ~/projects/infraguard
bash -n packaging/build-agent.sh packaging/build-master.sh
bash -n installer/install.sh master-installer/install.sh
grep -RnE 'SHA256|CHECKSUM|EXPECTED|PACKAGE_URL|sha256sum' \
  packaging installer master-installer
sed -n '1,220p' packaging/build-agent.sh
sed -n '1,220p' packaging/build-master.sh
~~~

Confirm that the **actual newer builder** packages the Agent diagnostics, shared core result pipeline, all eight collector modules, systemd units and runtime dependencies. Confirm SHA-256 checks at bootstrap and release download, archive extraction safety, backup snapshots, and rollback. The exact current checksum environment variable names were not visible in the available source—**do not guess or bypass them**.

### 3. Validate local source and regression tests before building

**Developer workstation, normal user:**

~~~bash
cd ~/projects/infraguard
for test in \
  tests/test_agent_endpoint.sh \
  tests/test_agent_transaction.sh \
  tests/test_agent_installer_lifecycle.sh \
  tests/test_agent_installer_integration.sh \
  tests/test_agent_external_recovery.sh \
  tests/test_agent_communication_resilience.sh \
  tests/test_agent_resilience_integration.sh
do
  echo "Running $test"
  bash "$test" || exit 1
done
git diff --check
~~~

**Historical evidence:** the two new local suites passed **10/10** and **8/8**, respectively, on November 14. No results are available for the complete seven-suite run after these changes. Six Master installer suites previously passed **72/72 assertions**, but do not assume a later checkout still passes. See docs/TESTING.md.

### 4. Build and distribute reviewed artifacts — lab only

**Developer workstation, normal user, only after steps 1–3 pass and code is reviewed:**

~~~bash
cd ~/projects/infraguard
./packaging/build-agent.sh
./packaging/build-master.sh
find packaging/dist packaging/dist-master -maxdepth 1 -type f -print
sha256sum packaging/dist/*.tar.gz packaging/dist-master/*.tar.gz
~~~

Historically packages were served from **packaging/dist** on port **8000** (Agent) and **packaging/dist-master** on **8001** (Master). Start the package servers using the current project's verified deployment procedure; the exact service invocation for the November build was not established in the accessible evidence.

### 5. Install the Master before enrolling the Agent

**On MASTER VM as root/sudo:** use the reviewed **November** packaging/install-master.sh and master-installer/install.sh. The older bootstrap accepted MASTER_PACKAGE_URL, but the November release requires an independently verified SHA-256 pin. Because the exact invocation and checksum variable names are not available here, an executable install command is intentionally **not supplied**. Identify the correct invocation in the checked-out installer and docs/08-installation-and-deployment.md after reconciliation. Do not install from the older September remote snapshot.

**On AGENT VM as root/sudo:** use the reviewed **November** packaging/install-agent.sh and installer/install.sh only after Master is healthy, with the checksum pin and enrollment values required by those scripts. Preserve the existing Agent ID and signing key during upgrades.

### 6. Configure Agent and monitoring

**On AGENT VM, root/sudo for editing /etc/infraguard/agent.conf.** Observed settings (sanitized example, not a complete installer-generated config):

~~~ini
INFRAGUARD_MASTER_ENDPOINT=http://MASTER_HOST:8080/api/v1/messages
INFRAGUARD_RUNTIME_INTERVAL=30
INFRAGUARD_DIAGNOSTIC_INTERVAL=60
~~~

The runtime also understands fallback names MASTER_ENDPOINT, RUNTIME_INTERVAL, DIAGNOSTIC_INTERVAL. Preserve all installer-managed values and Agent identity. Original observed file: **/etc/infraguard/agent.conf**; signing key is **/etc/infraguard/agent.key**. Do not commit either real file.

**Monitoring thresholds** in config/infraguard.conf (example values, sanitizing external target):

~~~ini
SERVICES="cron dbus NetworkManager"
CPU_WARNING=70
CPU_CRITICAL=90
MEMORY_WARNING=70
MEMORY_CRITICAL=90
DISK_WARNING=70
DISK_CRITICAL=90
ZOMBIE_WARNING=1
CONNECTIVITY_HOST="example.org"
HEALTHCHECK_URL="https://example.org"
CONNECTIVITY_TIMEOUT=5
~~~

Adjust SERVICES for units on the target distribution. Network failure or a stopped service should generate a health result, not an Agent process crash. The service's environment file uses exact installed format set by its installer.

### 7. Enable services and verify operation

**On MASTER VM, root/sudo (after successful Master install/configuration):**

~~~bash
sudo systemctl enable --now infraguard-master.service
systemctl is-active infraguard-master.service
systemctl show infraguard-master.service -p MainPID -p NRestarts
ss -ltn | grep ':8080'
journalctl -u infraguard-master.service --no-pager -n 50
~~~

**On AGENT VM, root/sudo (after enrollment, valid key and endpoint):**

~~~bash
sudo systemctl enable --now infraguard-agent.service
systemctl is-active infraguard-agent.service
systemctl show infraguard-agent.service -p MainPID -p NRestarts
journalctl -u infraguard-agent.service --no-pager -n 50
~~~

Both units use dedicated service accounts (Agent: infraguard; Master: infraguard-master), depend on time-sync services and use Restart=on-failure with RestartSec=5 in the tested lab. Exact unit paths: /etc/systemd/system/infraguard-agent.service and /etc/systemd/system/infraguard-master.service. The time-sync dependency is infraguard-time-sync.service.

**On MASTER VM, read-only; sudo may be needed for state permissions:**

~~~bash
sudo find /var/lib/infraguard-master/diagnostics -name '*.json' -type f -print
~~~

Expected: authorized Agent heartbeat HTTP 200 and eight categories under **/var/lib/infraguard-master/diagnostics/AGENT_ID/latest/**, with history.jsonl in the diagnostic state. Replace AGENT_ID with the real ID only locally. Master stored all eight categories in the verified November lab.

## Monitoring intervals, authentication and failure behavior

Agent runtime initializes identity/time sync and sends an Ed25519-signed heartbeat at the configured interval. Eight diagnostic categories are collected and signed periodically, POSTed to **/api/v1/messages**. Master verifies a registered Agent key, updates Agent liveness and persists diagnostics. Lab service config: **30-second heartbeat, 60-second diagnostics**. November uncommitted patch adds curl **5-second connect / 15-second total timeout**, delivery error classification **75**, and keeps recoverable delivery errors from exiting the runtime while preserving fatal signing/collector errors. **Fresh next-cycle reporting is not durable offline message replay.**

## Troubleshooting (observed failure → root cause → action)

| Symptom | Confirmed finding | Corrective action / validation |
|---|---|---|
| Agent restarts four times when Master reboots | curl error **7** returned while Bash runtime had errexit; systemd restarted exiting process | Local resilient delivery handling implemented and tested 10/10 + 8/8; live post-patch outage acceptance **pending** |
| Installer rollback or corrupt archive risk | Older distribution path lacked November release integrity protections | Use November checksum-pinned bootstrap and transactional installer, verified on Master with 72/72 local assertions |
| Signing input written twice; duplicate newline | Found in initial editing of agent/signing.sh | Replaced signing function with single input write, temporary cleanup in subshell and error checks; syntax verified |
| Earlier diagnostic errors could be masked | Calling functions inside if suppresses implicit errexit behavior | Added explicit return-value checks and delivery counting; integration tested |
| Master not reachable | curl 7=connection refused/unreachable; 28=timeout; 22=HTTP rejection | Verify service, endpoint, lab routing, and logs; never disable signature validation |
| Node status CRITICAL | A monitored failure is not necessarily a collector execution error | Inspect diagnostic category and metrics; collector must still deliver authenticated result |

**Agent VM, normal user:** journalctl -u infraguard-agent.service --no-pager -n 100 and systemctl show infraguard-agent.service -p MainPID -p NRestarts.

**Master VM, normal user:** journalctl -u infraguard-master.service --no-pager -n 100; verify listener and stored diagnostics.

## Backup, rollback and recovery

The November Master transactional installer was validated for snapshots, manifest/checksum verification, recovery and service-state rollback. A protected preupgrade backup was preserved during the successful same-version upgrade. **Do not copy example backup paths or restore commands into another host**, since actual archive IDs and checksum pins differ. Before upgrading, capture Agent ID, configuration/key ownership, Master registry, running service state and independent backups. Use the current installer recovery procedure, never blind file replacement. Reboot of Agent and Master was lab-verified; a Master outage originally caused Agent restarts, which the new patch aims to eliminate.

## Security and known limitations

- Never publish Agent private keys, enrollment tokens, passwords, .env files, logs, backups, client host details, or raw monitoring history.
- Repository remains **private**; documentation-only branch was created to avoid overwriting unpushed laptop commits.
- HTTP lab transport lacks confidentiality; deployment over untrusted networks requires TLS/reviewed threat model.
- No proof of durable diagnostic buffering/replay, bounded retention, production load handling or live acceptance of the modified runtime.
- Advanced SRE capabilities (self-healing, error budgets, dynamic monitoring cadence, RCA grouping, blue/green verification, UI) are **planned**, not available operational features.

## Continuation

See **docs/PROJECT_STATE.md** (precise checkpoint), **docs/TESTING.md** (evidence), **docs/TROUBLESHOOTING.md** (confirmed incidents), and **docs/DECISIONS.md** (architectural decisions). Complete all Agent regressions, inspect packaging dependencies and checksum-pinned install contract, then test live Agent-only network outage with unchanged process PID, restart count, Agent ID/key, and resumed eight-category signed reporting. Do not deploy before these gates pass.
