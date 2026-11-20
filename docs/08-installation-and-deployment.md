# Installation and Deployment

InfraGuard uses an autonomous build, publish, bootstrap, and installation workflow.

## Canonical Deployment Flow

```text
Source
  ↓
Build
  ↓
Validate package
  ↓
Publish to HTTP distribution directory
  ↓
Bootstrap
  ↓
Download package
  ↓
Validate package
  ↓
Stage
  ↓
Backup existing installation
  ↓
Activate
  ↓
Initialize / configure
```

No manual package extraction or production file copying is required.

## Distribution Servers

### Agent

The Agent package server listens on port `8000`.

Document root:

```text
packaging/dist/
```

Published artifacts:

```text
infraguard-agent-0.3.0.tar.gz
install-agent.sh
```

### Master

The Master package server listens on port `8001`.

Document root:

```text
packaging/dist-master/
```

Published artifacts:

```text
infraguard-master-0.3.0.tar.gz
install-master.sh
```

The existing HTTP package servers are not restarted by the build process.

## Building and Publishing

### Agent

Run on the development laptop:

```bash
./packaging/build-agent.sh
```

This creates, validates, and publishes the Agent package and bootstrap.

### Master

Run on the development laptop:

```bash
./packaging/build-master.sh
```

This creates, validates, and publishes the Master package and bootstrap.

No separate copy step is required.

## Agent Deployment

Run on the target Agent server:

```bash
cd /tmp

curl -fsSL   http://<package-server>:8000/install-agent.sh   -o install-agent.sh

chmod +x install-agent.sh

sudo AGENT_PACKAGE_URL="http://<package-server>:8000" \
     AGENT_PACKAGE_SHA256="<sha256 printed by build-agent.sh>" \
     ./install-agent.sh
```

The bootstrap verifies the package checksum, then invokes the packaged installer. Builds are reproducible, so the checksum of a version never changes.

### Agent installer options

Pass these as environment variables on the same `sudo` line. Options marked *saved* are written to `/etc/infraguard/agent.conf` and kept by later upgrades that do not set them again.

| Variable | Default | Purpose |
|---|---|---|
| `AGENT_PACKAGE_URL` | (required) | Where the package is served. |
| `AGENT_PACKAGE_SHA256` | (required) | Expected package checksum; a mismatch stops the install. |
| `INFRAGUARD_MASTER_ENDPOINT` | (required on first install) | Master address, e.g. `http://192.168.56.105:8080`. *Saved.* |
| `INFRAGUARD_RUNTIME_INTERVAL` | 60 | Heartbeat interval in seconds. *Saved.* |
| `INFRAGUARD_DIAGNOSTIC_INTERVAL` | 300 | Diagnostic interval in seconds. *Saved.* |
| `INFRAGUARD_SERVICES` | `sshd\|ssh cron\|crond chronyd\|chrony` | Monitored services; `\|` separates names of the same service on different distributions. *Saved.* |
| `INFRAGUARD_TIME_SYNC` | `chrony` | `chrony`: install and configure chrony. On Debian/Ubuntu this **removes systemd-timesyncd**, since the two cannot run together. `existing`: change nothing; the clock must already be synchronised by the host's own time service, or the install stops. *Saved.* |
| `INFRAGUARD_TIME_SERVERS` | (none) | Internal time servers added to chrony, e.g. `"ntp1.corp 10.0.0.5"`, for networks without public NTP. Chrony mode only. |

With `INFRAGUARD_TIME_SYNC=existing`, the clock diagnostic reads chrony if it is running, otherwise `timedatectl` (synchronised or not, without offset or server). Switching an existing Agent to `existing` removes InfraGuard's time-sync unit but leaves installed packages such as chrony in place.

**Agent 0.3.11 needs Master 0.3.10 or later.** From 0.3.11 the Agent sends diagnostic results with protocol 2 (a signed sequence number), so it can keep results that change a component's status while the Master is unreachable and send them afterwards. An older Master refuses protocol 2 with HTTP 400, and the Agent logs `Rejected by Master (HTTP 400)` every cycle. Upgrade the Master first. Heartbeats are unchanged, so the Agent still shows as online.

Kept results are stored in `/var/lib/infraguard/pending/` (at most 100, each at most 23 h 50 min old), next to `diagnostic.sequence` and `last-status`. Deleting them loses only the kept results; the Agent recreates the files.

## Master Deployment

Run on the target Master server:

```bash
cd /tmp

curl -fsSL   http://<package-server>:8001/install-master.sh   -o install-master.sh

chmod +x install-master.sh

sudo MASTER_PACKAGE_URL="http://<package-server>:8001" \
     MASTER_PACKAGE_SHA256="<sha256 printed by build-master.sh>" \
     ./install-master.sh
```

The bootstrap verifies the package checksum, then invokes the packaged installer.

The Master installer takes the same time options as the Agent: `INFRAGUARD_TIME_SYNC` (`chrony` by default, or `existing` to keep the host's own synchronised time service; saved in `master.conf` as `TIME_SYNC_MODE`) and `INFRAGUARD_TIME_SERVERS` (chrony mode only). The Master's clock matters more than an Agent's: it rejects every Agent message more than 5 minutes away from its own time.

## Deployment Principles

Do not manually extract production packages, copy production files, locate installers inside extracted archives, or restart the package HTTP servers.

## Master Receiver Service

InfraGuard v0.3.0 uses the Master receiver under systemd in the integration lab.

Service:

```bash
systemctl status infraguard-master.service

## The Master accepts Agent messages at:
http://<master-host>:8080/api/v1/messages
## Deployment Verification

After building:

```bash
ls -lh packaging/dist/
ls -lh packaging/dist-master/
```

Expected Agent distribution:

```text
infraguard-agent-0.3.0.tar.gz
install-agent.sh
```

Expected Master distribution:

```text
infraguard-master-0.3.0.tar.gz
install-master.sh
```

The HTTP package servers should return `200 OK` for the published bootstrap and package artifacts.
## Agent Installer Recovery

The Agent installer protects existing software and external runtime files during upgrades.

Recovery covers:
- Previous Agent software directory.
- Agent runtime configuration.
- Agent systemd service definition.
- Time-sync runtime script and systemd definition.
- Original Agent service activation and enablement state.

Recovery uses a private, root-owned directory and validates manifests and SHA-256 checksums before restoration.

Failed installations preserve recovery evidence for investigation.

The installer does not roll back pre-transaction host preparation operations such as Chrony configuration or package installation.

A successful controlled same-version Agent upgrade has been verified on the Ubuntu lab VM. Real failure-injection rollback remains a separate acceptance requirement.

## Master Installer Transaction and Recovery

InfraGuard Master v0.3.0 supports transactional installation
and same-version upgrades.

### Transaction Protection

- Previous Master software is backed up before replacement.
- External time-sync runtime files and systemd units are backed up.
- Existing Master configuration and persistent state are preserved.
- Original systemd service activation and enablement states are recorded.
- Installation failures trigger coordinated rollback.
- Failed recovery preserves diagnostic evidence for investigation.
- Successful transactions clean up their own temporary recovery artifacts.

### Package Integrity

- The bootstrap requires a trusted MASTER_PACKAGE_SHA256.
- The archive is verified before extraction or execution.
- The checksum is passed to the main installer.
- The main installer independently verifies its downloaded archive.
- Unsafe archive paths, symlinks, duplicate entries and version
  mismatches are rejected.

The expected checksum must come from a trusted release record,
not from the same untrusted HTTP download.

### Verification — November 12, 2026

- 72/72 local regression assertions passed across six suites.
- Master v0.3.0 same-version upgrade completed successfully.
- Master systemd service remained active and enabled after upgrade.
- Agent-to-Master HTTP communication resumed successfully.
- Eight diagnostic categories remained available.
- Diagnostic history continued updating after the upgrade.
- Existing recovery snapshots and independent backup were preserved.

Live rollback failure-injection on a disposable VM remains pending.
## Future Deployment Hardening

Future enhancements may include  signed release metadata, HTTPS package transport, release channels, version selection, automated upgrade orchestration, deployment health verification, and service management.
