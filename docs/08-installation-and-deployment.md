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

sudo AGENT_PACKAGE_URL="http://<package-server>:8000"   ./install-agent.sh
```

The bootstrap retrieves the versioned Agent package and invokes the packaged installer.

## Master Deployment

Run on the target Master server:

```bash
cd /tmp

curl -fsSL   http://<package-server>:8001/install-master.sh   -o install-master.sh

chmod +x install-master.sh

sudo MASTER_PACKAGE_URL="http://<package-server>:8001"   ./install-master.sh
```

The bootstrap retrieves the versioned Master package and invokes the packaged installer.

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
